from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, Self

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
GENERAL_RELEVANCE_GOLDEN = ROOT / "evals" / "general_relevance_golden.jsonl"
PACKAGED_GRAPH_PROJECTION_SHA256 = (
    "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
)
GENERAL_RELEVANCE_ROWS = tuple(
    json.loads(line) for line in GENERAL_RELEVANCE_GOLDEN.read_text(encoding="utf-8").splitlines()
)
GENERAL_RELEVANCE_MOVIE_QUESTIONS = frozenset(
    str(row["question"]) for row in GENERAL_RELEVANCE_ROWS if row["expected_domain"] == "movie"
)
GENERAL_RELEVANCE_OOD_QUESTIONS = frozenset(
    str(row["question"]) for row in GENERAL_RELEVANCE_ROWS if row["expected_domain"] == "ood"
)
GENERAL_RELEVANCE_MOVIE_CASE_BY_QUESTION = {
    str(row["question"]): str(row["case_id"])
    for row in GENERAL_RELEVANCE_ROWS
    if row["expected_domain"] == "movie"
}
GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENT_CASE_IDS = frozenset(
    {
        "cal-movie-04",
        "cal-movie-10",
        "cal-movie-15",
        "hold-movie-04",
    }
)
GENERAL_RELEVANCE_BOUNDED_PDF_CASE_IDS = frozenset(
    {
        "cal-movie-01",
        "cal-movie-02",
        "cal-movie-05",
        "cal-movie-06",
        "cal-movie-08",
    }
)
GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENCY = (
    "這個問題需要結構化欄位以外的分析證據；目前 Release "
    "不足以可靠判斷這項條件。請改問具體片名，或使用年代、類型、"
    "導演、演員等已治理欄位。"
)
GENERAL_RELEVANCE_MOVIE_FIXTURES = {
    "cal-movie-01": (
        "GOLDEN_CAL_01",
        "動作喜劇代表",
        "動作與喜劇結合快節奏笑料",
        "1985-01-01",
        "測試導演",
        "測試演員",
        "動作 / 喜劇",
    ),
    "cal-movie-02": (
        "GOLDEN_CAL_02",
        "七十年代功夫片",
        "功夫電影常以武打與師門衝突推進",
        "1975-01-01",
        "測試導演",
        "測試演員",
        "功夫 / 動作",
    ),
    "cal-movie-03": (
        "GOLDEN_CAL_03",
        "八十年代警匪片",
        "警匪對立與犯罪追查是代表元素",
        "1986-01-01",
        "測試導演",
        "測試演員",
        "犯罪 / 動作",
    ),
    "cal-movie-04": (
        "GOLDEN_CAL_04",
        "九十年代喜劇",
        "喜劇以都市生活與明星表演形成特色",
        "1994-01-01",
        "測試導演",
        "測試演員",
        "喜劇",
    ),
    "cal-movie-05": (
        "GOLDEN_CAL_05",
        "師徒電影",
        "師徒關係透過傳承與衝突呈現",
        "1980-01-01",
        "測試導演",
        "測試演員",
        "劇情",
    ),
    "cal-movie-06": (
        "GOLDEN_CAL_06",
        "都市空間電影",
        "都市空間透過街道與密集城市景觀呈現",
        "1988-01-01",
        "測試導演",
        "測試演員",
        "劇情",
    ),
    "cal-movie-07": (
        "GOLDEN_CAL_07",
        "武打喜劇",
        "功夫武打與喜劇節奏適合相關觀眾",
        "1978-01-01",
        "測試導演",
        "測試演員",
        "功夫 / 喜劇",
    ),
    "cal-movie-08": (
        "GOLDEN_CAL_08",
        "明快動作片",
        "節奏明快並以動作場面推進",
        "1988-01-01",
        "測試導演",
        "測試演員",
        "動作",
    ),
    "cal-movie-09": (
        "GOLDEN_CAL_09",
        "兄弟情電影",
        "只因片名命中兄弟關鍵詞而入選；這不證明其劇情或主題包含相關元素",
        "1986-01-01",
        "測試導演",
        "測試演員",
        "劇情",
    ),
    "cal-movie-10": (
        "GOLDEN_CAL_10",
        "犯罪角色電影",
        "警察、臥底與黑幫是犯罪片常見角色",
        "2002-01-01",
        "測試導演",
        "測試演員",
        "犯罪",
    ),
    "cal-movie-11": (
        "GOLDEN_CAL_11",
        "女性導演電影",
        "女性導演欄位命中 Release 受控名單；這只基於精確姓名匹配",
        "1990-01-01",
        "許鞍華",
        "測試演員",
        "劇情",
    ),
    "cal-movie-12": (
        "GOLDEN_CAL_12",
        "殭屍電影",
        "只因片名命中殭屍關鍵詞而入選；這不證明其劇情或主題包含相關元素",
        "1985-01-01",
        "測試導演",
        "測試演員",
        "恐怖 / 喜劇",
    ),
    "cal-movie-13": (
        "GOLDEN_CAL_13",
        "賭片",
        "只因片名命中賭字關鍵詞而入選；這不證明其劇情或主題包含相關元素",
        "1989-01-01",
        "測試導演",
        "測試演員",
        "劇情",
    ),
    "cal-movie-14": (
        "GOLDEN_CAL_14",
        "經典武俠片",
        "武俠世界以江湖與劍術展開",
        "1967-01-01",
        "測試導演",
        "測試演員",
        "武俠",
    ),
    "cal-movie-15": (
        "GOLDEN_CAL_15",
        "身份認同電影",
        "身份認同與歸屬感推動人物選擇",
        "1997-01-01",
        "測試導演",
        "測試演員",
        "劇情",
    ),
    "hold-movie-01": (
        "GOLDEN_HOLD_01",
        "六七十年代武俠",
        "武俠代表作品以江湖衝突見長",
        "1969-01-01",
        "測試導演",
        "測試演員",
        "武俠",
    ),
    "hold-movie-02": (
        "GOLDEN_HOLD_02",
        "經典愛情片",
        "愛情與離合構成經典敘事",
        "1996-01-01",
        "測試導演",
        "測試演員",
        "愛情",
    ),
    "hold-movie-03": (
        "GOLDEN_HOLD_03",
        "女性主角劇情片",
        "演員卡司欄位精確命中受控名單；這不代表她擔任主角",
        "1992-01-01",
        "測試導演",
        "張曼玉",
        "劇情",
    ),
    "hold-movie-04": (
        "GOLDEN_HOLD_04",
        "香港恐怖片",
        "恐怖類型包含鬼怪與靈異題材",
        "1982-01-01",
        "測試導演",
        "測試演員",
        "恐怖",
    ),
    "hold-movie-05": (
        "GOLDEN_HOLD_05",
        "家庭電影",
        "Release 類型欄位含家庭；這不是年齡分級，也不證明適合所有兒童",
        "2000-01-01",
        "測試導演",
        "測試演員",
        "家庭",
    ),
}
DEFAULT_SMOKE_BODY_LIMIT = 2 * 1024 * 1024
POSTER_SMOKE_BODY_LIMIT = 16 * 1024 * 1024
TAMPERED_SESSION_COOKIES = (
    "rag_demo_session=opaque-session-token-tampered",
    "rag_demo_session=tampered-opaque-session-token",
    "rag_demo_session=xpaque-session-token",
    "rag_demo_session=opaque-session-tokea",
    "rag_demo_session=opaque-session-toke",
)
TAMPERED_PROTECTED_ENDPOINTS = (
    ("GET", "/api/config"),
    ("POST", "/api/chat"),
    ("GET", "/api/posters/1978_ZQ_001"),
)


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


def _run_plan(script: Path, tmp_path: Path, *extra_arguments: str) -> dict[str, Any]:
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
            *extra_arguments,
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
    assert first["source_workspace_mutations"] == {
        "ignored_generated_roots": ["artifacts/", "assets/posters/"],
        "default_bundle_directory": "artifacts/rag-demo/v1.2-demo-deploy/",
        "derived_poster_directory": "assets/posters/derived/",
        "governed_source_inputs_mutated": False,
    }
    assert first["image_template"] == (
        "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo:<git-sha-12>"
    )
    assert first["steps"] == [
        "verify_source_release",
        "build_and_verify_bundle",
        "validate_exact_poster_allowlist",
        "smoke_prior_stable_before_mutation",
        "upload_private_release",
        "build_image",
        "deploy_ingest_job",
        "execute_and_wait_ingest_job",
        "require_zero_embedded_and_4664_skipped",
        "deploy_poster_verify_job",
        "execute_and_wait_poster_verify_job",
        "deploy_tagged_no_traffic_candidate",
        "smoke_candidate_before_promotion",
        "promote_with_etag_cas",
        "smoke_stable_service",
        "remove_owned_candidate_tag_with_etag_cas",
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


def test_deploy_plan_defaults_to_graph_disabled_and_forbids_a_projection_path(
    tmp_path: Path,
) -> None:
    plan = _run_plan(DEPLOY, tmp_path)

    assert plan["graph_atlas"] == {
        "enabled": False,
        "projection_id": None,
        "destination_prefix": None,
        "candidate_tag": "graph-atlas-candidate",
        "publication": None,
        "activation_job": None,
        "service_binding": {
            "RAG_GRAPH_ENABLED": "false",
            "RAG_GRAPH_PROJECTION_SHA256": None,
        },
    }
    result = subprocess.run(
        [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(DEPLOY),
            "-ProjectId",
            "motionexpaiweb",
            "-Region",
            "us-central1",
            "-GraphProjectionDirectory",
            str(tmp_path / "absent-projection"),
            "-PlanOnly",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )

    assert result.returncode != 0
    assert "GraphProjectionDirectory is forbidden" in result.stderr


def test_deploy_enabled_plan_accepts_an_absent_typed_projection_path_without_mutation(
    tmp_path: Path,
) -> None:
    projection = tmp_path / "does-not-exist" / "v1.2-kg1-a"

    plan = _run_plan(
        DEPLOY,
        tmp_path,
        "-EnableGraphAtlas",
        "-GraphProjectionDirectory",
        str(projection),
    )

    assert not projection.exists()
    assert plan["graph_atlas"] == {
        "enabled": True,
        "projection_id": "v1.2-kg1",
        "destination_prefix": "graph/v1.2-kg1/",
        "candidate_tag": "graph-atlas-candidate",
        "publication": {
            "ordered_objects": [
                "kg_entities.jsonl",
                "kg_aliases.jsonl",
                "kg_edges.jsonl",
                "kg_projection_manifest.json",
            ],
            "create_only": True,
            "manifest_last": True,
            "remote_byte_proof": "provider_md5_plus_sha256_metadata",
            "cache_control": "private,no-store",
        },
        "activation_job": {
            "name": "hk-movie-rag-ingest",
            "max_retries": 0,
            "args": [
                "ingest-kg-projection",
                "gs://motionexpaiweb-880586285913-hk-movie-rag-release/graph/v1.2-kg1/kg_projection_manifest.json",
                "--require-projection-id",
                "v1.2-kg1",
                "--require-projection-sha256",
                "<packaged-projection-digest>",
            ],
            "runtime_summary_source": "cloud_logging_exact_execution",
        },
        "service_binding": {
            "RAG_GRAPH_ENABLED": "true",
            "RAG_GRAPH_PROJECTION_SHA256": "<packaged-projection-digest>",
        },
    }
    assert plan["steps"].index("verify_graph_projection") < plan["steps"].index(
        "upload_graph_entities"
    )
    assert plan["steps"].index("upload_graph_entities") < plan["steps"].index(
        "upload_graph_aliases"
    )
    assert plan["steps"].index("upload_graph_aliases") < plan["steps"].index("upload_graph_edges")
    assert plan["steps"].index("upload_graph_edges") < plan["steps"].index(
        "upload_graph_manifest_last"
    )
    assert plan["steps"].index("smoke_prior_stable_before_mutation") < plan["steps"].index(
        "upload_graph_entities"
    )
    assert plan["steps"].index("smoke_candidate_before_promotion") < plan["steps"].index(
        "promote_with_etag_cas"
    )
    assert plan["steps"].index("promote_with_etag_cas") < plan["steps"].index(
        "smoke_stable_service"
    )
    assert plan["steps"].index("smoke_stable_service") < plan["steps"].index(
        "remove_owned_candidate_tag_with_etag_cas"
    )


def _write_graph_preflight_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    repo = tmp_path / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    (repo / "config" / "rag_demo.yaml").write_text("fixture: true\n", encoding="utf-8")
    authority_dir = repo / "src" / "hk_movie_rag" / "authorities"
    authority_dir.mkdir(parents=True)
    projection = repo / "artifacts" / "kg" / "v1.2-kg1-a"
    projection.mkdir(parents=True)
    artifact_rows = {
        "kg_entities.jsonl": b'{"entity":"fixture"}\n',
        "kg_aliases.jsonl": b'{"alias":"fixture"}\n',
        "kg_edges.jsonl": b'{"edge":"fixture"}\n',
    }
    artifact_counts = {
        "kg_entities.jsonl": 10_730,
        "kg_aliases.jsonl": 14_602,
        "kg_edges.jsonl": 32_083,
    }
    for name, body in artifact_rows.items():
        (projection / name).write_bytes(body)
    authority = {
        "artifacts": [
            {
                "path": name,
                "row_count": artifact_counts[name],
                "sha256": hashlib.sha256(body).hexdigest(),
                "size_bytes": len(body),
            }
            for name, body in sorted(artifact_rows.items())
        ],
        "expected_counts": {
            "aliases": {"genre": 33, "movie": 8526, "person": 6043, "total": 14602},
            "edges": {
                "ACTED_IN": 13740,
                "DIRECTED_BY": 5185,
                "HAS_GENRE": 6189,
                "WRITTEN_BY": 6969,
                "total": 32083,
            },
            "entities": {"genre": 33, "movie": 4658, "person": 6039, "total": 10730},
        },
        "movies_artifact_sha256": "1" * 64,
        "normalization_policy_sha256": "2" * 64,
        "projection_digest": PACKAGED_GRAPH_PROJECTION_SHA256,
        "projection_id": "v1.2-kg1",
        "rag_config_sha256": "4" * 64,
        "rag_movie_set_sha256": "5" * 64,
        "rag_release_id": "v1.2-demo",
        "recommendation_policy_sha256": "6" * 64,
        "release_manifest_file_sha256": "7" * 64,
        "schema_version": "1.0",
        "upstream_source_manifest_sha256": "8" * 64,
    }
    authority_bytes = (
        json.dumps(authority, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    (authority_dir / "kg_projection_v1_2_kg1.json").write_bytes(authority_bytes)
    (projection / "kg_projection_manifest.json").write_bytes(authority_bytes)
    source = repo / "governed-source"
    source.mkdir()
    (source / ".gitkeep").write_text("", encoding="utf-8")
    (repo / ".gitignore").write_text("local-events.jsonl\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    local_log = repo / "local-events.jsonl"
    fake_uv = bin_dir / "uv.ps1"
    fake_uv.write_text(
        "$entry = [ordered]@{ tool = 'uv'; args = @($args); "
        "access_code = $env:RAG_DEMO_ACCESS_KEY; db_password = $env:DB_PASSWORD; "
        "test_database_url = $env:HK_MOVIE_RAG_TEST_DATABASE_URL } "
        "| ConvertTo-Json -Compress\n"
        f"Add-Content -LiteralPath '{local_log}' -Value $entry\n"
        "if ($args[0] -eq 'run' -and $args[1] -eq 'hk-movie-rag' -and "
        "$args[2] -eq 'verify-kg-projection') {\n"
        '  \'{"alias_count":14602,"edge_count":32083,"entity_count":10730,'
        '"projection_digest":"' + PACKAGED_GRAPH_PROJECTION_SHA256 + '",'
        '"projection_id":"v1.2-kg1","rag_release_id":"v1.2-demo",'
        '"valid":true}\' | Write-Output\n'
        "  exit 0\n"
        "}\n"
        "Write-Error 'fixture stops after graph verification'\n"
        "exit 9\n",
        encoding="utf-8",
    )
    gcloud_marker = tmp_path / "gcloud-called"
    (bin_dir / "gcloud.ps1").write_text(
        f"Set-Content -LiteralPath '{gcloud_marker}' -Value called\nexit 97\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["RAG_DEMO_ACCESS_KEY"] = "operator-only-test-key"
    env["DB_PASSWORD"] = "database-canary-must-not-reach-child"
    env["HK_MOVIE_RAG_TEST_DATABASE_URL"] = "postgresql://canary.invalid/test"
    return script_dir / DEPLOY.name, source, projection, local_log, env


def _run_graph_preflight_apply(
    script: Path,
    source: Path,
    projection: Path,
    env: dict[str, str],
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
            "-EnableGraphAtlas",
            "-GraphProjectionDirectory",
            str(projection),
            "-Apply",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )


def test_graph_apply_verifies_the_exact_contained_projection_before_cloud(
    tmp_path: Path,
) -> None:
    script, source, projection, local_log, env = _write_graph_preflight_fixture(tmp_path)

    result = _run_graph_preflight_apply(script, source, projection, env)

    assert result.returncode != 0
    events = [json.loads(line) for line in local_log.read_text(encoding="utf-8").splitlines()]
    assert events[0] == {
        "tool": "uv",
        "args": [
            "run",
            "hk-movie-rag",
            "verify-kg-projection",
            str(projection / "kg_projection_manifest.json"),
        ],
        "access_code": None,
        "db_password": None,
        "test_database_url": None,
    }
    assert not (tmp_path / "gcloud-called").exists()


@pytest.mark.parametrize("violation", ["outside", "extra", "authority-drift"])
def test_graph_apply_rejects_projection_boundary_drift_before_any_child_process(
    tmp_path: Path,
    violation: str,
) -> None:
    script, source, projection, local_log, env = _write_graph_preflight_fixture(tmp_path)
    if violation == "outside":
        outside = tmp_path / "outside"
        shutil.copytree(projection, outside)
        projection = outside
    elif violation == "extra":
        (projection / "rogue.json").write_text("{}\n", encoding="utf-8")
    else:
        (projection / "kg_projection_manifest.json").write_text("{}\n", encoding="utf-8")

    result = _run_graph_preflight_apply(script, source, projection, env)

    assert result.returncode != 0
    assert not local_log.exists()
    assert not (tmp_path / "gcloud-called").exists()


def test_graph_apply_rejects_a_contained_projection_directory_reparse_point(
    tmp_path: Path,
) -> None:
    script, source, projection, local_log, env = _write_graph_preflight_fixture(tmp_path)
    link = projection.parent / "v1.2-kg1-link"
    try:
        os.symlink(projection, link, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")
    repo = script.parents[2]
    _git(repo, "add", str(link.relative_to(repo)))
    _git(repo, "commit", "-m", "add reparse fixture")

    result = _run_graph_preflight_apply(script, source, link, env)

    assert result.returncode != 0
    assert "reparse" in result.stderr.lower()
    assert not local_log.exists()
    assert not (tmp_path / "gcloud-called").exists()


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
    env["RAG_DEMO_ACCESS_KEY"] = "provenance-test-access-code"

    dirty = _run_deploy_apply(script_dir / DEPLOY.name, source, env)
    assert dirty.returncode != 0
    dirty_receipt = json.loads(dirty.stdout)
    assert dirty_receipt["status"] == "failed"
    assert dirty_receipt["stage"] == "local_preflight"
    assert dirty_receipt["error_code"] == "deployment_local_preflight_failed"
    assert dirty.stderr == ""

    rogue.unlink()
    ignored_only = _run_deploy_apply(script_dir / DEPLOY.name, source, env)
    assert ignored_only.returncode != 0
    ignored_receipt = json.loads(ignored_only.stdout)
    assert ignored_receipt["status"] == "failed"
    assert ignored_receipt["stage"] == "rag_bundle_verify"
    assert ignored_receipt["error_code"] == "deployment_rag_bundle_verify_failed"
    assert ignored_only.stderr == ""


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


def _write_offline_deploy_fixture(
    tmp_path: Path, *, graph_enabled: bool, scenario: str = "happy"
) -> dict[str, Any]:
    script, source, projection, _, env = _write_graph_preflight_fixture(tmp_path)
    repo = script.parents[2]
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[project]\nname='fixture'\nversion='0'\n", encoding="utf-8"
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "src" / "fixture.py").write_text("FIXTURE = True\n", encoding="utf-8")
    release = source / "data" / "release" / "v1.2"
    release.mkdir(parents=True)
    (release / "release_manifest.json").write_text("{}\n", encoding="utf-8")
    with (repo / ".gitignore").open("a", encoding="utf-8") as stream:
        stream.write("governed-source/artifacts/\ngoverned-source/assets/\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "complete offline fixture")

    stable_revision = "hk-movie-rag-demo-00001-old"
    candidate_revision = "hk-movie-rag-demo-00002-new"
    stable_url = "https://hk-movie-rag-demo-fixture-uc.a.run.app"
    candidate_url = f"https://graph-atlas-candidate---{stable_url.removeprefix('https://')}"
    state_path = tmp_path / "offline-deploy-state.json"
    state = {
        "scenario": scenario,
        "graph_enabled": graph_enabled,
        "stable_revision": stable_revision,
        "candidate_revision": candidate_revision,
        "latest_revision": stable_revision,
        "candidate_tag": False,
        "stable_url": stable_url,
        "candidate_url": candidate_url,
        "etag": "fixture-etag-1",
        "generation": 1,
        "objects": {},
        "object_describes": {},
        "events": [],
        "smokes": [],
        "patches": [],
        "patch_attempts": [],
        "job_deploys": 0,
        "job_executes": 0,
        "job_execution_lists": 0,
        "generation_zero_races": 0,
        "v2_gets": 0,
        "candidate_tag_name": "graph-atlas-candidate",
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")

    fake_driver = tmp_path / "bin" / "fake_deploy.py"
    fake_driver.write_text(
        r"""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys

STATE = Path(os.environ["FAKE_DEPLOY_STATE"])
state = json.loads(STATE.read_text(encoding="utf-8"))
args = sys.argv[2:]
mode = sys.argv[1]
BUCKET = "motionexpaiweb-880586285913-hk-movie-rag-release"
PROJECT = "motionexpaiweb"
PROJECT_NUMBER = "880586285913"
REGION = "us-central1"
SERVICE = "hk-movie-rag-demo"
IMAGE_DIGEST = "sha256:" + "d" * 64
PRIOR_DIGEST = "sha256:" + "e" * 64
PROJECTION = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
ASSET = "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051"

def save():
    STATE.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")

def event(tool, **values):
    state["events"].append({"tool": tool, **values})
    save()

def option(name, default=None):
    if name in args:
        return args[args.index(name) + 1]
    prefix = name + "="
    for value in args:
        if value.startswith(prefix):
            return value[len(prefix):]
    return default

def deployed_option(deploy, name):
    values = []
    for index, value in enumerate(deploy):
        if value == name and index + 1 < len(deploy):
            values.append(deploy[index + 1])
        elif value.startswith(name + "="):
            values.append(value.split("=", 1)[1])
    return values[-1] if values else None

def deployed_csv(deploy, name):
    value = deployed_option(deploy, name)
    return None if value is None else value.split(",") if value else []

def deployed_integer(deploy, name):
    value = deployed_option(deploy, name)
    return int(value) if value is not None and value.isdigit() else value

def deployed_timeout_seconds(deploy):
    value = deployed_option(deploy, "--task-timeout")
    if value is not None and value.endswith("s") and value[:-1].isdigit():
        return int(value[:-1])
    return value

def deployed_environment(deploy):
    environment = []
    plain_values = deployed_csv(deploy, "--set-env-vars")
    if plain_values is not None:
        for assignment in plain_values:
            name, separator, value = assignment.partition("=")
            environment.append(
                {"name": name, "value": value}
                if separator
                else {"name": name}
            )
    secret_values = deployed_csv(deploy, "--set-secrets")
    if secret_values is not None:
        for assignment in secret_values:
            name, separator, reference = assignment.partition("=")
            secret, version_separator, version = reference.rpartition(":")
            secret_ref = {"name": secret if version_separator else reference}
            if version_separator:
                secret_ref["key"] = version
            environment.append(
                {"name": name, "valueFrom": {"secretKeyRef": secret_ref}}
                if separator
                else {"name": name}
            )
    return environment, plain_values is not None or secret_values is not None

def uploaded_object(local, uri):
    body = local.read_bytes()
    object_name = uri.split(f"gs://{BUCKET}/", 1)[1]
    metadata = option("--custom-metadata", "sha256=" + hashlib.sha256(body).hexdigest())
    return {
        "name": object_name, "bucket": BUCKET,
        "generation": str(len(state["objects"]) + 1), "size": len(body),
        "content_type": option("--content-type"),
        "cache_control": option("--cache-control"),
        "custom_fields": {"sha256": metadata.split("=", 1)[1]},
        "md5_hash": option(
            "--content-md5",
            base64.b64encode(hashlib.md5(body).digest()).decode(),
        ),
    }

def service_v1():
    traffic = [{"revisionName": state["stable_revision"], "percent": 100}]
    if state["candidate_tag"]:
        traffic.append({
            "revisionName": state["candidate_revision"],
            "percent": 0,
            "tag": state.get("candidate_tag_name", "graph-atlas-candidate"),
            "url": state["candidate_url"],
        })
    return {
        "metadata": {
            "name": SERVICE,
            "generation": state["generation"],
            "annotations": {"run.googleapis.com/invoker-iam-disabled": "true"},
        },
        "status": {
            "observedGeneration": state["generation"],
            "conditions": [{"type": "Ready", "status": "True"}],
            "url": state["stable_url"],
            "latestCreatedRevisionName": state["latest_revision"],
            "latestReadyRevisionName": state["latest_revision"],
            "traffic": traffic,
        },
    }

def env_entries():
    values = state.get("candidate_env", {})
    entries = [{"name": key, "value": value} for key, value in values.items()]
    for key, value in state.get("candidate_secrets", {}).items():
        name, version = value.rsplit(":", 1)
        entries.append({
            "name": key,
            "valueFrom": {"secretKeyRef": {"name": name, "key": version}},
        })
    return entries

def revision_v1(name):
    common = {
        "metadata": {"name": name, "generation": 1},
        "status": {
            "observedGeneration": 1,
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    if name == state["stable_revision"] and name != state["candidate_revision"]:
        common["spec"] = {"containers": [{
            "image": f"{REGION}-docker.pkg.dev/{PROJECT}/hk-movie-rag/demo@{PRIOR_DIGEST}",
            "env": [{"name": "RAG_IMAGE_DIGEST", "value": PRIOR_DIGEST}],
        }]}
        return common
    common["metadata"]["annotations"] = {
        "run.googleapis.com/cloudsql-instances": f"{PROJECT}:{REGION}:hk-movie-rag-pg",
        "autoscaling.knative.dev/maxScale": "3",
    }
    common["spec"] = {
        "serviceAccountName": f"hk-rag-runtime@{PROJECT}.iam.gserviceaccount.com",
        "containerConcurrency": 20,
        "timeoutSeconds": 300,
        "containers": [{
            "image": state.get("candidate_image"),
            "resources": {"limits": {"cpu": "1", "memory": "1Gi"}},
            "ports": [{"containerPort": 8080, "name": "http1"}],
            "env": env_entries(),
        }],
    }
    return common

def job_v1(name):
    deploys = [
        item["args"]
        for item in state["events"]
        if item["tool"] == "gcloud"
        and item["args"][:4] == ["run", "jobs", "deploy", name]
    ]
    if not deploys:
        return None
    deploy = deploys[-1]
    environment, environment_present = deployed_environment(deploy)
    container = {}
    image = deployed_option(deploy, "--image")
    if image is not None:
        container["image"] = image
    for flag, key in (("--command", "command"), ("--args", "args")):
        value = deployed_csv(deploy, flag)
        if value is not None:
            container[key] = value
    if environment_present:
        container["env"] = environment
    limits = {}
    for flag, key in (("--cpu", "cpu"), ("--memory", "memory")):
        value = deployed_option(deploy, flag)
        if value is not None:
            limits[key] = value
    if limits:
        container["resources"] = {"limits": limits}
    task_spec = {"containers": [container]}
    retries = deployed_integer(deploy, "--max-retries")
    if retries is not None:
        task_spec["maxRetries"] = retries
    deployed_service_account = deployed_option(deploy, "--service-account")
    if deployed_service_account is not None:
        task_spec["serviceAccountName"] = deployed_service_account
    timeout = deployed_timeout_seconds(deploy)
    if timeout is not None:
        task_spec["timeoutSeconds"] = timeout
    execution_spec = {"template": {"spec": task_spec}}
    for flag, key in (("--parallelism", "parallelism"), ("--tasks", "taskCount")):
        value = deployed_integer(deploy, flag)
        if value is not None:
            execution_spec[key] = value
    job_template = {
        "metadata": {
            "annotations": {
                "run.googleapis.com/client-name": "gcloud",
                "run.googleapis.com/client-version": "553.0.0",
            },
            "labels": {"client.knative.dev/nonce": "fake-deploy-nonce"},
        },
        "spec": execution_spec,
    }
    connection = deployed_option(deploy, "--set-cloudsql-instances")
    if connection is not None:
        job_template["metadata"]["annotations"][
            "run.googleapis.com/cloudsql-instances"
        ] = connection
    generation = len(deploys) + 1
    deployed_project = deployed_option(deploy, "--project")
    deployed_region = deployed_option(deploy, "--region")
    value = {
        "apiVersion": "run.googleapis.com/v1",
        "kind": "Job",
        "metadata": {
            "generation": generation, "name": name,
            "namespace": PROJECT_NUMBER if deployed_project == PROJECT else deployed_project,
            "labels": {
                "cloud.googleapis.com/location": deployed_region,
                "run.googleapis.com/lastUpdatedTime": "2026-08-17T00:00:00Z",
            },
            "annotations": {
                "run.googleapis.com/client-name": "gcloud",
                "run.googleapis.com/client-version": "553.0.0",
                "run.googleapis.com/creatorEmail": "creator@example.com",
                "run.googleapis.com/lastModifierEmail": "modifier@example.com",
                "run.googleapis.com/operation-id": "operation-123",
                "serving.knative.dev/creator": "creator@example.com",
                "serving.knative.dev/lastModifier": "modifier@example.com",
            },
        },
        "spec": {"template": job_template},
        "status": {
            "observedGeneration": generation,
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    if (
        state["scenario"].startswith("job_runtime_")
        and name == "hk-movie-rag-ingest"
        and len(deploys) == 1
    ):
        drift = state["scenario"].removeprefix("job_runtime_")
        if drift == "root-extra":
            value["unexpectedRuntime"] = True
        elif drift == "job-metadata-extra":
            value["metadata"]["unexpectedRuntime"] = True
        elif drift == "job-spec-extra":
            value["spec"]["runExecutionToken"] = "forbidden-token"
        elif drift == "job-template-extra":
            job_template["unexpectedRuntime"] = True
        elif drift == "job-template-metadata-extra":
            job_template["metadata"]["labels"]["forbidden"] = "true"
        elif drift == "job-template-nonce-type":
            job_template["metadata"]["labels"]["client.knative.dev/nonce"] = True
        elif drift == "job-annotation-binary-auth":
            value["metadata"]["annotations"][
                "run.googleapis.com/binary-authorization"
            ] = "default"
        elif drift == "job-annotation-breakglass":
            value["metadata"]["annotations"][
                "run.googleapis.com/binary-authorization-breakglass"
            ] = "true"
        elif drift == "job-annotation-unknown":
            value["metadata"]["annotations"]["example.com/forbidden"] = "true"
        elif drift == "template-client-name-missing":
            job_template["metadata"]["annotations"].pop(
                "run.googleapis.com/client-name"
            )
        elif drift == "template-client-name-wrong":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-name"
            ] = "other-client"
        elif drift == "template-client-name-type":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-name"
            ] = True
        elif drift == "template-client-version-missing":
            job_template["metadata"]["annotations"].pop(
                "run.googleapis.com/client-version"
            )
        elif drift == "template-client-version-wrong":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-version"
            ] = "999.0.0"
        elif drift == "template-client-version-type":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-version"
            ] = True
        elif drift == "annotation-vpc":
            job_template["metadata"]["annotations"].update({
                "run.googleapis.com/vpc-access-connector": "projects/p/locations/r/connectors/c",
                "run.googleapis.com/vpc-access-egress": "all-traffic",
            })
        elif drift == "annotation-network":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/network-interfaces"
            ] = '[{"network":"default"}]'
        elif drift == "annotation-encryption":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/encryption-key"
            ] = "projects/p/locations/r/keyRings/k/cryptoKeys/c"
        elif drift == "annotation-unknown":
            job_template["metadata"]["annotations"]["example.com/forbidden"] = "true"
        elif drift == "execution-delay":
            execution_spec["delayExecution"] = True
        elif drift == "execution-priority":
            execution_spec["priorityTier"] = "FLEX"
        elif drift == "execution-extra":
            execution_spec["unexpectedRuntime"] = True
        elif drift == "task-template-extra":
            execution_spec["template"]["metadata"] = {
                "annotations": {
                    "run.googleapis.com/cloudsql-instances": connection,
                },
            }
        elif drift == "task-node-selector":
            task_spec["nodeSelector"] = {"run.googleapis.com/accelerator": "nvidia-l4"}
        elif drift == "task-extra":
            task_spec["unexpectedRuntime"] = True
        elif drift == "container-working-dir":
            container["workingDir"] = "/tmp"
        elif drift == "container-startup-probe":
            container["startupProbe"] = {"tcpSocket": {"port": 8080}}
        elif drift == "container-liveness-probe":
            container["livenessProbe"] = {"tcpSocket": {"port": 8080}}
        elif drift == "container-image-pull-policy":
            container["imagePullPolicy"] = "Always"
        elif drift == "container-extra":
            container["unexpectedRuntime"] = True
    return value

def write_bundle():
    output = Path(option("--output"))
    derived = Path(option("--source-root")) / "assets" / "posters" / "derived"
    output.mkdir(parents=True, exist_ok=True)
    derived.mkdir(parents=True, exist_ok=True)
    body = b"x"
    digest = hashlib.sha256(body).hexdigest()
    rows = []
    for index in range(4545):
        movie_id = f"M{index:04d}"
        (derived / f"{movie_id}.webp").write_bytes(body)
        rows.append({
            "record_kind": "poster", "movie_id": movie_id, "is_primary": True,
            "quality_status": "machine_passed",
            "derived_object_uri": f"assets/posters/derived/{movie_id}.webp",
            "derived_mime_type": "image/webp", "derived_content_sha256": digest,
            "derived_byte_length": 1,
        })
    for index in range(113):
        rows.append({
            "record_kind": "poster", "movie_id": f"U{index:04d}",
            "is_primary": True, "quality_status": "unavailable",
        })
    (output / "rag_bundle.jsonl").write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )
    (output / "rag_release_manifest.json").write_text("{}\n", encoding="utf-8")

if mode == "uv":
    event(
        "uv",
        args=args,
        access_present=bool(os.environ.get("RAG_DEMO_ACCESS_KEY")),
        database_present=any(os.environ.get(name) for name in (
            "DB_PASSWORD", "DATABASE_URL", "HK_MOVIE_RAG_TEST_DATABASE_URL"
        )),
        private_bucket=os.environ.get("RAG_EXPECTED_PRIVATE_BUCKET"),
    )
    if args[:3] == ["run", "hk-movie-rag", "verify-kg-projection"]:
        print(json.dumps({
            "alias_count": 14602, "edge_count": 32083, "entity_count": 10730,
            "projection_digest": PROJECTION, "projection_id": "v1.2-kg1",
            "rag_release_id": "v1.2-demo", "valid": True,
        }))
    elif args[:3] == ["run", "hk-movie-rag", "verify-release"]:
        pass
    elif args[:3] == ["run", "hk-movie-rag", "build-rag-bundle"]:
        write_bundle()
    elif args[:3] == ["run", "hk-movie-rag", "verify-rag-bundle"]:
        print(json.dumps({
            "valid": True, "movie_count": 4658, "poster_row_count": 4658,
            "primary_poster_row_count": 4658, "approved_poster_object_count": 4545,
            "unavailable_poster_row_count": 113, "document_count": 2,
            "pdf_passage_count": 6, "embedding_dimension": 768,
            "embedding_model": "gemini-embedding-2",
        }))
    elif args[:2] == ["run", "python"]:
        revision = option("--expected-revision")
        base_url = option("--base-url")
        if base_url == state["candidate_url"]:
            role = "candidate"
        elif revision == state["candidate_revision"]:
            role = "stable"
        elif state["patches"] and state["patches"][-1] == "rollback":
            role = "rollback"
        else:
            role = "prior"
        state["smokes"].append(role)
        save()
        if state["scenario"] == f"{role}_smoke_failure":
            print("provider stderr contained ACCESS-CANARY and DATABASE-CANARY", file=sys.stderr)
            raise SystemExit(19)
        checks = {
            name: (20 if name.startswith("general_relevance_") else True)
            for name in [
                "authenticated_config", "comedy_exact_three", "deep_aces_go_places",
                "deep_drunken_master", "followup_inherits_comedy_and_excludes_prior",
                "general_relevance_movie_cases", "general_relevance_ood_cases",
                "incorrect_access_code_rejected", "known_unavailable_poster",
                "known_unavailable_poster_card", "login", "logout", "metadata_answer",
                "out_of_domain_rejected", "person_and_genre_exact_three",
                "person_followup_excludes_prior", "person_simplified_default_five",
                "person_simplified_exact_three", "person_traditional_default_five",
                "person_traditional_exact_three", "post_logout_chat_rejected",
                "post_logout_config_rejected", "poster_aces_go_places",
                "poster_drunken_master", "public_health", "returned_posters",
                "s_tier_only_excludes_b_tier", "tampered_session_cookie_rejected",
                "unauthenticated_chat_rejected", "unauthenticated_poster_rejected",
            ]
        }
        if option("--expected-graph-mode") == "enabled":
            checks.update({name: True for name in [
                "graph_auth_first", "graph_available_poster", "graph_exact_movie",
                "graph_explanation_ordered", "graph_paths", "graph_person_name_only",
                "graph_recommendations_deterministic", "graph_simplified_collision",
                "graph_three_hop_and_fourth_rejected", "graph_unavailable_poster",
            ]})
        print(json.dumps({
            "schema_version": "rag-demo-live-smoke/v1", "passed": True,
            "access_code": "[REDACTED]", "base_url": base_url, "checks": checks,
        }))
    else:
        print("unexpected fake uv invocation", file=sys.stderr)
        raise SystemExit(98)
    raise SystemExit(0)

event(
    "gcloud",
    args=args,
    secret_present=any(os.environ.get(name) for name in (
        "RAG_DEMO_ACCESS_KEY", "DB_PASSWORD", "DATABASE_URL",
        "HK_MOVIE_RAG_TEST_DATABASE_URL", "RAG_EXPECTED_PRIVATE_BUCKET",
    )),
)
key = tuple(value for value in args if not value.startswith("--"))
if args[:3] == ["storage", "objects", "describe"]:
    uri = args[3]
    count = state["object_describes"].get(uri, 0) + 1
    state["object_describes"][uri] = count
    value = state["objects"].get(uri)
    if (
        state["scenario"] == "final_graph_generation_drift"
        and uri.endswith("/graph/v1.2-kg1/kg_entities.jsonl")
        and count == 4
        and value is not None
    ):
        value["generation"] = str(int(value["generation"]) + 100)
        state["objects"][uri] = value
    save()
    if value is None:
        print("404 not found", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(value))
elif args[:2] == ["storage", "cp"]:
    local = Path(args[2])
    uri = args[3]
    description = uploaded_object(local, uri)
    if (
        state["scenario"] in {
            "generation_zero_race_exact", "generation_zero_race_mismatch"
        }
        and uri.endswith("/graph/v1.2-kg1/kg_entities.jsonl")
        and state["generation_zero_races"] == 0
    ):
        state["generation_zero_races"] += 1
        if state["scenario"] == "generation_zero_race_mismatch":
            description["custom_fields"]["sha256"] = "0" * 64
        state["objects"][uri] = description
        save()
        print("412 generation precondition failed", file=sys.stderr)
        raise SystemExit(1)
    state["objects"][uri] = description
    save()
elif args[:3] == ["storage", "buckets", "describe"]:
    print(json.dumps({
        "location": "US-CENTRAL1", "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
    }))
elif args[:2] == ["storage", "rsync"]:
    pass
elif args[:2] == ["storage", "ls"]:
    print("\n".join(
        f"gs://{BUCKET}/assets/posters/derived/M{index:04d}.webp"
        for index in range(4545)
    ))
elif args[:2] == ["builds", "submit"]:
    pass
elif args[:5] == ["artifacts", "docker", "images", "describe", args[4]]:
    print(json.dumps({"image_summary": {"digest": IMAGE_DIGEST}}))
elif args[:3] == ["sql", "instances", "describe"]:
    print(json.dumps({"connectionName": f"{PROJECT}:{REGION}:hk-movie-rag-pg"}))
elif args[:3] == ["secrets", "versions", "list"]:
    name = args[3]
    print(json.dumps([{
        "name": f"projects/880586285913/secrets/{name}/versions/1", "state": "ENABLED"
    }]))
elif args[:3] == ["run", "jobs", "describe"]:
    job = args[3]
    if state["scenario"] == "missing_ingest_job" and job == "hk-movie-rag-ingest":
        print("404 not found", file=sys.stderr)
        raise SystemExit(1)
    if job in {"hk-movie-rag-ingest", "hk-movie-rag-poster-verify"}:
        if state["scenario"] == "job_namespace_project_id":
            namespace = PROJECT
        elif state["scenario"] == "drifted_poster_job" and job == "hk-movie-rag-poster-verify":
            namespace = "drifted-project"
        elif state["scenario"] == "ambiguous_poster_job" and job == "hk-movie-rag-poster-verify":
            namespace = [PROJECT_NUMBER, PROJECT]
        else:
            namespace = PROJECT_NUMBER
        print(json.dumps(job_v1(job) or {
            "apiVersion": "run.googleapis.com/v1",
            "kind": "Job",
            "metadata": {
                "name": job,
                "namespace": namespace,
                "labels": {"cloud.googleapis.com/location": REGION},
            },
        }))
    else:
        print("404 not found", file=sys.stderr)
        raise SystemExit(1)
elif args[:5] == ["run", "jobs", "executions", "list", args[4]]:
    state["job_execution_lists"] += 1
    save()
    active_list = (
        int(state["scenario"].removeprefix("active_execution_"))
        if state["scenario"].startswith("active_execution_")
        else None
    )
    if (
        active_list is not None
        and state["job_execution_lists"] == active_list
    ):
        job = option("--job")
        print(json.dumps([{
            "name": f"projects/{PROJECT}/locations/{REGION}/jobs/{job}/executions/{job}-zzzzz",
            "completionStatus": "EXECUTION_RUNNING",
        }]))
    else:
        print("[]")
elif args[:3] == ["run", "jobs", "deploy"]:
    state["job_deploys"] += 1
    save()
elif args[:3] == ["run", "jobs", "execute"]:
    state["job_executes"] += 1
    save()
    job = args[3]
    if job == "hk-movie-rag-ingest":
        suffix = "abcde" if state["job_executes"] == 1 else "fghij"
    else:
        suffix = "pqrst"
    print(json.dumps({"name": f"{job}-{suffix}"}))
elif args[:4] == ["run", "jobs", "executions", "describe"]:
    completion = (
        "EXECUTION_FAILED"
        if state["scenario"].startswith("job_runtime_")
        and args[4].startswith("hk-movie-rag-ingest-")
        else "EXECUTION_SUCCEEDED"
    )
    print(json.dumps({"name": args[4], "completionStatus": completion}))
elif args[:2] == ["logging", "read"]:
    execution = "hk-movie-rag-ingest-fghij"
    print(json.dumps([{
        "resource": {"type": "cloud_run_job", "labels": {
            "job_name": "hk-movie-rag-ingest", "location": REGION, "project_id": PROJECT,
        }},
        "labels": {"run.googleapis.com/execution_name": execution},
        "logName": f"projects/{PROJECT}/logs/run.googleapis.com%2Fstdout",
        "jsonPayload": {
            "active": True, "alias_count": 14602, "edge_count": 32083,
            "entity_count": 10730,
            "predicate_counts": {"ACTED_IN": 13740, "DIRECTED_BY": 5185,
                                 "HAS_GENRE": 6189, "WRITTEN_BY": 6969},
            "projection_digest": PROJECTION, "projection_id": "v1.2-kg1",
            "rag_release_id": "v1.2-demo", "run_id": "a" * 32,
        },
    }]))
elif args[:3] == ["run", "services", "describe"]:
    print(json.dumps(service_v1()))
elif args[:3] == ["run", "revisions", "describe"]:
    print(json.dumps(revision_v1(args[3])))
elif args[:2] == ["run", "deploy"]:
    state["candidate_tag"] = True
    state["latest_revision"] = state["candidate_revision"]
    state["candidate_image"] = option("--image")
    state["candidate_env"] = dict(
        entry.split("=", 1) for entry in option("--set-env-vars").split(",")
    )
    state["candidate_secrets"] = dict(
        entry.split("=", 1) for entry in option("--set-secrets").split(",")
    )
    save()
    print(json.dumps(service_v1()))
else:
    print(json.dumps({"unexpected": args}), file=sys.stderr)
    raise SystemExit(97)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    bin_dir = fake_driver.parent
    (bin_dir / "uv.ps1").write_text(
        f'& "{sys.executable}" "{fake_driver}" uv @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )
    (bin_dir / "gcloud.ps1").write_text(
        f'& "{sys.executable}" "{fake_driver}" gcloud @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )
    access_canary = "ACCESS-CANARY"
    database_canary = "DATABASE-CANARY"
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["FAKE_DEPLOY_STATE"] = str(state_path)
    env["RAG_DEMO_TEST_MODE"] = "offline-fake-gcloud"
    env["RAG_DEMO_ACCESS_KEY"] = access_canary
    env["DB_PASSWORD"] = database_canary
    env["HK_MOVIE_RAG_TEST_DATABASE_URL"] = "postgresql://DATABASE-CANARY.invalid/test"
    return {
        "script": script,
        "source": source,
        "projection": projection,
        "env": env,
        "state": state_path,
        "graph_enabled": graph_enabled,
        "access_canary": access_canary,
        "database_canary": database_canary,
    }


@contextmanager
def _offline_cloud_run_v2_server(state_path: Path) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _state(self) -> dict[str, Any]:
            return json.loads(state_path.read_text(encoding="utf-8"))

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @staticmethod
        def _service(state: dict[str, Any]) -> dict[str, Any]:
            service_name = (
                "projects/motionexpaiweb/locations/us-central1/services/hk-movie-rag-demo"
            )
            traffic = [
                {
                    "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
                    "revision": state["stable_revision"],
                    "percent": 100,
                }
            ]
            statuses = [dict(traffic[0], uri=state["stable_url"])]
            if state["candidate_tag"]:
                candidate = {
                    "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
                    "revision": state["candidate_revision"],
                    "percent": 0,
                    "tag": state.get("candidate_tag_name", "graph-atlas-candidate"),
                }
                traffic.append(candidate)
                statuses.append(dict(candidate, uri=state["candidate_url"]))
            return {
                "name": service_name,
                "generation": str(state["generation"]),
                "observedGeneration": str(state["generation"]),
                "etag": state["etag"],
                "uri": state["stable_url"],
                "latestCreatedRevision": f"{service_name}/revisions/{state['latest_revision']}",
                "latestReadyRevision": f"{service_name}/revisions/{state['latest_revision']}",
                "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
                "reconciling": False,
                "traffic": traffic,
                "trafficStatuses": statuses,
            }

        def do_GET(self) -> None:
            state = self._state()
            state["v2_gets"] += 1
            if (
                state["scenario"] == "etag_drift"
                and state["candidate_tag"]
                and state["v2_gets"] >= 2
            ):
                state["etag"] = "fixture-etag-drifted"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            self._write(200, self._service(state))

        def do_PATCH(self) -> None:
            state = self._state()
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            targets = body["traffic"]
            stable = targets[0]["revision"]
            preserve = len(targets) == 2
            if preserve and stable == state["candidate_revision"]:
                transition = "promote"
            elif preserve:
                transition = "rollback"
            elif stable == state["candidate_revision"]:
                transition = "cleanup"
            else:
                transition = "rollback_cleanup"
            state["patch_attempts"].append(transition)
            state_path.write_text(json.dumps(state), encoding="utf-8")
            if body.get("etag") != state["etag"]:
                self._write(409, {"error": "etag mismatch"})
                return
            if state["scenario"] == "cleanup_failure" and transition == "cleanup":
                self._write(500, {"error": "controlled cleanup failure"})
                return
            state["patches"].append(transition)
            state["stable_revision"] = stable
            state["candidate_tag"] = preserve
            state["generation"] += 1
            state["etag"] = f"fixture-etag-{state['generation']}"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            self._write(
                200,
                {
                    "name": (
                        "projects/motionexpaiweb/locations/us-central1/operations/fixture-op-"
                        + str(state["generation"])
                    ),
                    "done": True,
                    "response": self._service(state),
                },
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}/"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _run_offline_deploy_apply(fixture: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    with _offline_cloud_run_v2_server(fixture["state"]) as origin:
        arguments = [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(fixture["script"]),
            "-ProjectId",
            "motionexpaiweb",
            "-Region",
            "us-central1",
            "-SourceRoot",
            str(fixture["source"]),
            "-TestJobPollMilliseconds",
            "1",
            "-TestJobDeadlineSeconds",
            "10",
            "-TestCloudRunV2Origin",
            origin,
        ]
        if fixture["graph_enabled"]:
            arguments.extend(
                [
                    "-EnableGraphAtlas",
                    "-GraphProjectionDirectory",
                    str(fixture["projection"]),
                ]
            )
        arguments.append("-Apply")
        return subprocess.run(
            arguments,
            cwd=fixture["script"].parents[2],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=fixture["env"],
            timeout=90,
        )


def _expected_job_deploy_call(
    *,
    job_name: str,
    environment: tuple[str, ...],
    arguments: tuple[str, ...],
) -> list[str]:
    return [
        "run",
        "jobs",
        "deploy",
        job_name,
        "--image",
        ("us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + "d" * 64),
        "--region=us-central1",
        "--service-account=hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com",
        "--set-cloudsql-instances",
        "motionexpaiweb:us-central1:hk-movie-rag-pg",
        "--set-env-vars",
        ",".join(environment),
        "--set-secrets",
        "DB_PASSWORD=hk-rag-db-password:1",
        "--command=hk-movie-rag",
        "--args",
        ",".join(arguments),
        "--tasks=1",
        "--parallelism=1",
        "--max-retries=0",
        "--task-timeout=86400s",
        "--cpu=2",
        "--memory=2Gi",
        "--project=motionexpaiweb",
        "--quiet",
    ]


def _seed_reusable_candidate(fixture: dict[str, Any]) -> dict[str, Any]:
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    digest = "sha256:" + "d" * 64
    state["candidate_tag"] = True
    state["latest_revision"] = state["candidate_revision"]
    state["candidate_image"] = (
        "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@" + digest
    )
    state["candidate_env"] = {
        "GOOGLE_CLOUD_PROJECT": "motionexpaiweb",
        "VERTEX_LOCATION": "global",
        "RAG_RELEASE_ID": "v1.2-demo",
        "RAG_EMBEDDING_MODEL": "gemini-embedding-2",
        "RAG_EMBEDDING_DIMENSION": "768",
        "RAG_GENERATION_MODEL": "gemini-3.5-flash-lite",
        "RAG_RELEASE_BUCKET": "motionexpaiweb-880586285913-hk-movie-rag-release",
        "RAG_RELEVANCE_POLICY_SHA256": (
            "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
        ),
        "RAG_POSTER_AUTHORITY_SHA256": (
            "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
        ),
        "RAG_IMAGE_DIGEST": digest,
        "DB_NAME": "hk_movie_rag",
        "DB_USER": "hk_rag_app",
        "INSTANCE_CONNECTION_NAME": "motionexpaiweb:us-central1:hk-movie-rag-pg",
        "RAG_GRAPH_ENABLED": "true",
        "RAG_GRAPH_PROJECTION_SHA256": PACKAGED_GRAPH_PROJECTION_SHA256,
    }
    state["candidate_secrets"] = {
        "DB_PASSWORD": "hk-rag-db-password:1",
        "RAG_DEMO_ACCESS_KEY": "hk-rag-demo-key:1",
    }
    fixture["state"].write_text(json.dumps(state), encoding="utf-8")
    return state


def _offline_graph_object_description(
    fixture: dict[str, Any],
    file_name: str,
    *,
    generation: int,
) -> tuple[str, dict[str, Any]]:
    path = fixture["projection"] / file_name
    body = path.read_bytes()
    bucket = "motionexpaiweb-880586285913-hk-movie-rag-release"
    object_name = f"graph/v1.2-kg1/{file_name}"
    uri = f"gs://{bucket}/{object_name}"
    return uri, {
        "name": object_name,
        "bucket": bucket,
        "generation": str(generation),
        "size": len(body),
        "content_type": (
            "application/json"
            if file_name == "kg_projection_manifest.json"
            else "application/x-ndjson"
        ),
        "cache_control": "private,no-store",
        "custom_fields": {"sha256": hashlib.sha256(body).hexdigest()},
        "md5_hash": base64.b64encode(hashlib.md5(body).digest()).decode(),
    }


def _seed_offline_graph_objects(
    fixture: dict[str, Any],
    file_names: tuple[str, ...],
    *,
    conflicting: bool = False,
) -> None:
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    for generation, file_name in enumerate(file_names, start=10):
        uri, description = _offline_graph_object_description(
            fixture,
            file_name,
            generation=generation,
        )
        if conflicting:
            description["custom_fields"]["sha256"] = "0" * 64
        state["objects"][uri] = description
    fixture["state"].write_text(json.dumps(state), encoding="utf-8")


def test_deploy_offline_apply_enabled_happy_path_is_ordered_and_redacted(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=True)
    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "succeeded"
    assert receipt["graph_atlas"]["enabled"] is True
    assert receipt["graph_atlas"]["local_verification"] == {
        "projection_id": "v1.2-kg1",
        "projection_digest": PACKAGED_GRAPH_PROJECTION_SHA256,
        "entity_count": 10730,
        "alias_count": 14602,
        "edge_count": 32083,
    }
    assert [item["object_name"] for item in receipt["graph_atlas"]["objects"]] == [
        "graph/v1.2-kg1/kg_entities.jsonl",
        "graph/v1.2-kg1/kg_aliases.jsonl",
        "graph/v1.2-kg1/kg_edges.jsonl",
        "graph/v1.2-kg1/kg_projection_manifest.json",
    ]
    assert receipt["graph_atlas"]["activation"]["execution"] == ("hk-movie-rag-ingest-fghij")
    assert (
        receipt["graph_atlas"]["activation"]["runtime_summary"]["projection_digest"]
        == PACKAGED_GRAPH_PROJECTION_SHA256
    )
    assert receipt["promotion"] == {
        "completed": True,
        "revision": "hk-movie-rag-demo-00002-new",
    }
    assert receipt["stable_smoke"]["passed"] is True
    assert receipt["tag_cleanup"] == {
        "completed": True,
        "tag": "graph-atlas-candidate",
    }
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["smokes"] == ["prior", "candidate", "stable"]
    assert state["patches"] == ["promote", "cleanup"]
    assert state["stable_revision"] == "hk-movie-rag-demo-00002-new"
    assert state["candidate_tag"] is False
    events = state["events"]

    def event_index(predicate: Any) -> int:
        return next(index for index, event in enumerate(events) if predicate(event))

    local_graph_verify = event_index(
        lambda event: event["tool"] == "uv" and "verify-kg-projection" in event["args"]
    )
    prior_smoke = event_index(
        lambda event: (
            event["tool"] == "uv"
            and event["args"][:2] == ["run", "python"]
            and "hk-movie-rag-demo-00001-old" in event["args"]
        )
    )
    first_release_create = event_index(
        lambda event: event["tool"] == "gcloud" and event["args"][:2] == ["storage", "cp"]
    )
    graph_log = event_index(
        lambda event: event["tool"] == "gcloud" and event["args"][:2] == ["logging", "read"]
    )
    service_deploy = event_index(
        lambda event: event["tool"] == "gcloud" and event["args"][:2] == ["run", "deploy"]
    )
    candidate_smoke = event_index(
        lambda event: (
            event["tool"] == "uv"
            and event["args"][:2] == ["run", "python"]
            and state["candidate_url"] in event["args"]
        )
    )
    assert local_graph_verify < prior_smoke < first_release_create < graph_log
    assert graph_log < service_deploy < candidate_smoke
    job_mutation_indexes = [
        index
        for index, event in enumerate(events)
        if event["tool"] == "gcloud"
        and event["args"][:3] in (["run", "jobs", "deploy"], ["run", "jobs", "execute"])
    ]
    assert len(job_mutation_indexes) == 6
    for index in job_mutation_indexes:
        mutation = events[index]
        prior = events[index - 1]
        assert prior["tool"] == "gcloud"
        assert prior["args"][:4] == ["run", "jobs", "executions", "list"]
        assert prior["args"][4] == f"--job={mutation['args'][3]}"
    job_deploy_indexes = [
        index
        for index, event in enumerate(events)
        if event["tool"] == "gcloud" and event["args"][:3] == ["run", "jobs", "deploy"]
    ]
    assert len(job_deploy_indexes) == 3
    job_deploy_calls = [events[index]["args"] for index in job_deploy_indexes]
    assert job_deploy_calls == [
        _expected_job_deploy_call(
            job_name="hk-movie-rag-ingest",
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "RAG_GCP_PROJECT_ID=motionexpaiweb",
                "RAG_VERTEX_LOCATION=global",
            ),
            arguments=(
                "ingest-rag-bundle",
                (
                    "gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
                    "rag/v1.2-demo-mvp1/rag_release_manifest.json"
                ),
                "--require-existing-active",
                "--require-embedded",
                "0",
                "--require-skipped",
                "4664",
            ),
        ),
        _expected_job_deploy_call(
            job_name="hk-movie-rag-ingest",
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "RAG_GCP_PROJECT_ID=motionexpaiweb",
                "RAG_RELEASE_BUCKET=motionexpaiweb-880586285913-hk-movie-rag-release",
            ),
            arguments=(
                "ingest-kg-projection",
                (
                    "gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
                    "graph/v1.2-kg1/kg_projection_manifest.json"
                ),
                "--require-projection-id",
                "v1.2-kg1",
                "--require-projection-sha256",
                PACKAGED_GRAPH_PROJECTION_SHA256,
            ),
        ),
        _expected_job_deploy_call(
            job_name="hk-movie-rag-poster-verify",
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "GOOGLE_CLOUD_PROJECT=motionexpaiweb",
            ),
            arguments=(
                "verify-poster-fleet",
                "--release-id",
                "v1.2-demo",
                "--bucket",
                "motionexpaiweb-880586285913-hk-movie-rag-release",
                "--workers",
                "16",
            ),
        ),
    ]
    for deploy_index in job_deploy_indexes:
        deploy = events[deploy_index]
        job = deploy["args"][3]
        describe_index = next(
            index
            for index in range(deploy_index + 1, len(events))
            if events[index]["tool"] == "gcloud"
            and events[index]["args"][:4] == ["run", "jobs", "describe", job]
        )
        active_index = next(
            index
            for index in range(describe_index + 1, len(events))
            if events[index]["tool"] == "gcloud"
            and events[index]["args"][:4] == ["run", "jobs", "executions", "list"]
            and events[index]["args"][4] == f"--job={job}"
        )
        execute_index = next(
            index
            for index in range(active_index + 1, len(events))
            if events[index]["tool"] == "gcloud"
            and events[index]["args"][:4] == ["run", "jobs", "execute", job]
        )
        assert deploy_index < describe_index < active_index < execute_index
        assert "--parallelism=1" in deploy["args"]
    serialized = result.stdout + result.stderr + json.dumps(state)
    assert fixture["access_canary"] not in serialized
    assert fixture["database_canary"] not in serialized


def test_offline_job_readback_reflects_omitted_deploy_service_account(
    tmp_path: Path,
) -> None:
    """Breaks if the stateful fake ignores the actual Job deploy argv."""
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=False)
    script = fixture["script"]
    source = script.read_text(encoding="utf-8")
    flag = '    "--service-account=$serviceAccount",\n'
    assert flag in source
    script.write_text(source.replace(flag, "", 1), encoding="utf-8")
    repo = script.parents[2]
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "omit ingest job service account")

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    assert result.stdout, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rag_ingest_job"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["job_deploys"] == 1
    assert state["job_executes"] == 0


@pytest.mark.parametrize(
    "scenario",
    [
        "job_runtime_root-extra",
        "job_runtime_job-metadata-extra",
        "job_runtime_job-spec-extra",
        "job_runtime_job-template-extra",
        "job_runtime_job-template-metadata-extra",
        "job_runtime_job-template-nonce-type",
        "job_runtime_job-annotation-binary-auth",
        "job_runtime_job-annotation-breakglass",
        "job_runtime_job-annotation-unknown",
        "job_runtime_template-client-name-missing",
        "job_runtime_template-client-name-wrong",
        "job_runtime_template-client-name-type",
        "job_runtime_template-client-version-missing",
        "job_runtime_template-client-version-wrong",
        "job_runtime_template-client-version-type",
        "job_runtime_annotation-vpc",
        "job_runtime_annotation-network",
        "job_runtime_annotation-encryption",
        "job_runtime_annotation-unknown",
        "job_runtime_execution-delay",
        "job_runtime_execution-priority",
        "job_runtime_execution-extra",
        "job_runtime_task-template-extra",
        "job_runtime_task-node-selector",
        "job_runtime_task-extra",
        "job_runtime_container-working-dir",
        "job_runtime_container-startup-probe",
        "job_runtime_container-liveness-probe",
        "job_runtime_container-image-pull-policy",
        "job_runtime_container-extra",
    ],
)
def test_offline_apply_rejects_every_unapproved_job_runtime_field_before_execution(
    tmp_path: Path,
    scenario: str,
) -> None:
    """Breaks if an unapproved observed Job field survives into execution."""
    fixture = _write_offline_deploy_fixture(
        tmp_path,
        graph_enabled=False,
        scenario=scenario,
    )

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rag_ingest_job"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["job_deploys"] == 1
    assert state["job_executes"] == 0


@pytest.mark.parametrize(
    ("scenario", "described_jobs"),
    [
        ("missing_ingest_job", ["hk-movie-rag-ingest"]),
        (
            "drifted_poster_job",
            ["hk-movie-rag-ingest", "hk-movie-rag-poster-verify"],
        ),
        (
            "ambiguous_poster_job",
            ["hk-movie-rag-ingest", "hk-movie-rag-poster-verify"],
        ),
    ],
)
def test_deploy_offline_apply_requires_exact_preexisting_job_identities_before_mutation(
    tmp_path: Path,
    scenario: str,
    described_jobs: list[str],
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path,
        graph_enabled=True,
        scenario=scenario,
    )

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "existing_job_identity"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    observed_describes = [
        event["args"][3]
        for event in state["events"]
        if event["tool"] == "gcloud" and event["args"][:3] == ["run", "jobs", "describe"]
    ]
    assert observed_describes == described_jobs
    assert state["job_deploys"] == 0
    assert state["job_executes"] == 0


def test_deploy_offline_apply_accepts_v1_project_id_job_namespace(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path,
        graph_enabled=True,
        scenario="job_namespace_project_id",
    )

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "succeeded"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["job_deploys"] == 3
    assert state["job_executes"] == 3


@pytest.mark.parametrize(
    "file_name",
    ["kg_entities.jsonl", "kg_projection_manifest.json"],
)
def test_deploy_offline_apply_conflicting_graph_object_prevents_all_graph_creates(
    tmp_path: Path,
    file_name: str,
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=True)
    _seed_offline_graph_objects(fixture, (file_name,), conflicting=True)

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["stage"] == "immutable_graph_upload"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    graph_creates = [
        event
        for event in state["events"]
        if event["tool"] == "gcloud"
        and event["args"][:2] == ["storage", "cp"]
        and "/graph/v1.2-kg1/" in event["args"][3]
    ]
    assert graph_creates == []
    assert state["job_deploys"] == 0


@pytest.mark.parametrize(
    ("scenario", "should_succeed"),
    [
        ("generation_zero_race_exact", True),
        ("generation_zero_race_mismatch", False),
        ("final_graph_generation_drift", False),
    ],
)
def test_deploy_offline_apply_generation_zero_race_and_final_reread_are_exact(
    tmp_path: Path,
    scenario: str,
    should_succeed: bool,
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path,
        graph_enabled=True,
        scenario=scenario,
    )

    result = _run_offline_deploy_apply(fixture)

    assert (result.returncode == 0) is should_succeed
    receipt = json.loads(result.stdout)
    if should_succeed:
        assert receipt["status"] == "succeeded"
    else:
        assert receipt["status"] == "failed"
        assert receipt["stage"] == "immutable_graph_upload"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    if scenario.startswith("generation_zero_race"):
        assert state["generation_zero_races"] == 1
    if not should_succeed:
        assert state["job_deploys"] == 0


def test_deploy_offline_apply_exact_graph_replay_creates_nothing(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=True)
    graph_files = (
        "kg_entities.jsonl",
        "kg_aliases.jsonl",
        "kg_edges.jsonl",
        "kg_projection_manifest.json",
    )
    _seed_offline_graph_objects(fixture, graph_files)

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 0, result.stdout + result.stderr
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert not any(
        event["tool"] == "gcloud"
        and event["args"][:2] == ["storage", "cp"]
        and "/graph/v1.2-kg1/" in event["args"][3]
        for event in state["events"]
    )


@pytest.mark.parametrize(
    ("list_index", "expected_stage", "job_deploys", "job_executes"),
    [
        (1, "rag_ingest_job", 0, 0),
        (2, "rag_ingest_job", 1, 0),
        (3, "graph_activation_job", 1, 1),
        (4, "graph_activation_job", 2, 1),
        (5, "poster_verify_job", 2, 2),
        (6, "poster_verify_job", 3, 2),
    ],
)
def test_deploy_offline_apply_rejects_active_execution_before_every_job_mutation(
    tmp_path: Path,
    list_index: int,
    expected_stage: str,
    job_deploys: int,
    job_executes: int,
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path,
        graph_enabled=True,
        scenario=f"active_execution_{list_index}",
    )

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["stage"] == expected_stage
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["job_deploys"] == job_deploys
    assert state["job_executes"] == job_executes
    assert state["job_execution_lists"] == list_index


@pytest.mark.parametrize(
    ("scenario", "expected_stage", "smokes", "patches", "attempts", "stable", "tagged"),
    [
        (
            "candidate_smoke_failure",
            "candidate_smoke",
            ["prior", "candidate"],
            [],
            [],
            "hk-movie-rag-demo-00001-old",
            True,
        ),
        (
            "stable_smoke_failure",
            "stable_smoke_failed_rolled_back",
            ["prior", "candidate", "stable", "rollback"],
            ["promote", "rollback", "rollback_cleanup"],
            ["promote", "rollback", "rollback_cleanup"],
            "hk-movie-rag-demo-00001-old",
            False,
        ),
        (
            "cleanup_failure",
            "candidate_tag_cleanup",
            ["prior", "candidate", "stable"],
            ["promote"],
            ["promote", "cleanup"],
            "hk-movie-rag-demo-00002-new",
            True,
        ),
    ],
)
def test_deploy_offline_apply_failures_preserve_owned_transition_boundaries(
    tmp_path: Path,
    scenario: str,
    expected_stage: str,
    smokes: list[str],
    patches: list[str],
    attempts: list[str],
    stable: str,
    tagged: bool,
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=True, scenario=scenario)
    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == expected_stage
    assert set(receipt) == {
        "schema_version",
        "status",
        "stage",
        "error_code",
        "release_id",
        "graph_atlas_enabled",
        "prior_revision",
        "candidate_revision",
        "graph_execution",
        "prior_smoke_passed",
        "candidate_smoke_passed",
        "promotion_completed",
        "stable_smoke_passed",
        "tag_cleanup_completed",
        "rollback_status",
    }
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["smokes"] == smokes
    assert state["patches"] == patches
    assert state["patch_attempts"] == attempts
    assert state["stable_revision"] == stable
    assert state["candidate_tag"] is tagged
    if scenario == "stable_smoke_failure":
        assert receipt["rollback_status"] == "verified_and_tag_removed"
        assert receipt["tag_cleanup_completed"] is True
    else:
        assert receipt["rollback_status"] == "not_used"
    serialized = result.stdout + result.stderr
    assert fixture["access_canary"] not in serialized
    assert fixture["database_canary"] not in serialized


def test_deploy_offline_apply_disabled_keeps_tagged_safety_without_graph_work(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=False)
    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["graph_atlas"] == {
        "enabled": False,
        "local_verification": None,
        "manifest_file_sha256": None,
        "objects": [],
        "activation": None,
    }
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["patches"] == ["promote", "cleanup"]
    assert state["smokes"] == ["prior", "candidate", "stable"]
    assert state["candidate_env"]["RAG_GRAPH_ENABLED"] == "false"
    assert "RAG_GRAPH_PROJECTION_SHA256" not in state["candidate_env"]
    assert state["job_executes"] == 2
    assert not any(
        event["tool"] == "uv" and "verify-kg-projection" in event["args"]
        for event in state["events"]
    )
    assert not any(
        event["tool"] == "gcloud"
        and ("logging" in event["args"] or "graph/v1.2-kg1" in " ".join(event["args"]))
        for event in state["events"]
    )


def test_deploy_offline_apply_children_receive_only_the_smoke_access_secret(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path, graph_enabled=True, scenario="candidate_smoke_failure"
    )
    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    gcloud_events = [event for event in state["events"] if event["tool"] == "gcloud"]
    uv_events = [event for event in state["events"] if event["tool"] == "uv"]
    assert gcloud_events and all(event["secret_present"] is False for event in gcloud_events)
    smoke_events = [event for event in uv_events if event["args"][:2] == ["run", "python"]]
    ordinary_events = [event for event in uv_events if event not in smoke_events]
    assert smoke_events and all(event["access_present"] is True for event in smoke_events)
    assert all(event["private_bucket"].endswith("-hk-movie-rag-release") for event in smoke_events)
    assert all(event["database_present"] is False for event in smoke_events)
    assert ordinary_events and all(event["access_present"] is False for event in ordinary_events)
    assert all(event["database_present"] is False for event in ordinary_events)
    assert fixture["access_canary"] not in result.stdout + result.stderr
    assert fixture["database_canary"] not in result.stdout + result.stderr


def test_deploy_offline_apply_safe_rerun_reuses_the_owned_candidate(
    tmp_path: Path,
) -> None:
    fixture = _write_offline_deploy_fixture(
        tmp_path, graph_enabled=True, scenario="candidate_smoke_failure"
    )
    first = _run_offline_deploy_apply(fixture)
    assert first.returncode == 1
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    state["scenario"] = "happy"
    fixture["state"].write_text(json.dumps(state), encoding="utf-8")

    rerun = _run_offline_deploy_apply(fixture)

    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    deploy_calls = [
        event
        for event in state["events"]
        if event["tool"] == "gcloud" and event["args"][:2] == ["run", "deploy"]
    ]
    assert len(deploy_calls) == 1
    assert state["smokes"] == ["prior", "candidate", "prior", "candidate", "stable"]
    assert state["patches"] == ["promote", "cleanup"]
    assert state["candidate_tag"] is False


@pytest.mark.parametrize("drift", ["image", "environment", "etag", "unowned_tag"])
def test_deploy_offline_apply_rejects_unowned_reusable_candidate_drift(
    tmp_path: Path, drift: str
) -> None:
    fixture = _write_offline_deploy_fixture(tmp_path, graph_enabled=True)
    state = _seed_reusable_candidate(fixture)
    if drift == "image":
        state["candidate_image"] = state["candidate_image"].replace("d" * 64, "c" * 64)
    elif drift == "environment":
        state["candidate_env"]["RAG_GRAPH_ENABLED"] = "false"
    elif drift == "etag":
        state["scenario"] = "etag_drift"
    else:
        state["candidate_tag_name"] = "not-owned"
    fixture["state"].write_text(json.dumps(state), encoding="utf-8")

    result = _run_offline_deploy_apply(fixture)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    state = json.loads(fixture["state"].read_text(encoding="utf-8"))
    assert state["patch_attempts"] == []
    assert "candidate" not in state["smokes"]
    assert not any(
        event["tool"] == "gcloud" and event["args"][:2] == ["run", "deploy"]
        for event in state["events"]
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


def test_deploy_preflight_rejects_posters_above_the_serving_ceiling() -> None:
    """Breaks if deployment mutates cloud state before detecting an oversized poster."""
    source = DEPLOY.read_text(encoding="utf-8")
    allowlist = source.split("function Assert-ExactPosterAllowlist", 1)[1].split("function ", 1)[0]

    assert "[int64]$record.derived_byte_length -gt 16777216" in allowlist
    assert "$file.Length -gt 16777216" in allowlist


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


def _session_cookie_jar(
    *,
    domain_specified: bool = False,
    domain_initial_dot: bool = False,
    secure: bool = True,
    path: str = "/",
) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    jar.set_cookie(
        http.cookiejar.Cookie(
            version=0,
            name="rag_demo_session",
            value=_SmokeHandler.session_token,
            port=None,
            port_specified=False,
            domain=".127.0.0.1" if domain_initial_dot else "127.0.0.1",
            domain_specified=domain_specified,
            domain_initial_dot=domain_initial_dot,
            path=path,
            path_specified=True,
            secure=secure,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
        )
    )
    return jar


class _SmokeHandler(BaseHTTPRequestHandler):
    access_code = "top-secret-never-print"
    session_token = "opaque-session-token-never-print"
    serving_revision = "hk-movie-rag-demo-00010-abc"
    image_digest = f"sha256:{'1' * 64}"
    graph_enabled: ClassVar[bool] = False
    graph_person_id = "person-name:62630d4373189c93198bfe2348f71812a1d495b0a582b66c6a52e97caf9fb51a"
    private_bucket = "fixture-project-123-hk-movie-rag-release"
    unavailable_movie_id = "1970_MTXD_001"
    extra_recommendation: ClassVar[str | None] = None
    person_credit_mismatch: ClassVar[bool] = False
    person_followup_overlap: ClassVar[bool] = False
    person_genre_mismatch: ClassVar[bool] = False
    comedy_non_exact_genre: ClassVar[bool] = False
    followup_non_exact_genre: ClassVar[bool] = False
    person_non_exact_genre: ClassVar[bool] = False
    metadata_answer_missing_year: ClassVar[bool] = False
    metadata_answer_missing_director: ClassVar[bool] = False
    metadata_wrong_release_date: ClassVar[bool] = False
    metadata_wrong_director: ClassVar[bool] = False
    drunken_topic_drift: ClassVar[bool] = False
    aces_topic_drift: ClassVar[bool] = False
    drunken_question_echo: ClassVar[bool] = False
    aces_question_echo: ClassVar[bool] = False
    ood_evidence_leak: ClassVar[bool] = False
    irrelevant_answer: ClassVar[bool] = False
    wrong_citation: ClassVar[bool] = False
    null_poster_serves: ClassVar[bool] = False
    wrong_rights_status: ClassVar[bool] = False
    config_extra_secret: ClassVar[bool] = False
    chat_extra_forbidden_key: ClassVar[bool] = False
    session_extra_cookie_value: ClassVar[str | None] = None
    duplicate_header_values: ClassVar[tuple[str, str] | None] = None
    accept_any_access_code: ClassVar[bool] = False
    wrong_code_sets_session_cookie: ClassVar[bool] = False
    accept_any_session_cookie: ClassVar[bool] = False
    accept_tampered_config_cookie: ClassVar[bool] = False
    accept_tampered_chat_cookie: ClassVar[bool] = False
    accept_tampered_poster_cookie: ClassVar[bool] = False
    accept_session_token_suffix: ClassVar[bool] = False
    session_cookie_missing_attributes: ClassVar[bool] = False
    session_cookie_domain_attribute: ClassVar[bool] = False
    logout_cookie_missing_attributes: ClassVar[bool] = False
    logout_cookie_domain_attribute: ClassVar[bool] = False
    redirect_health: ClassVar[bool] = False
    redirect_config: ClassVar[bool] = False
    chat_requests: ClassVar[list[dict[str, Any]]] = []
    requested_posters: ClassVar[list[str]] = []
    poster_request_headers: ClassVar[list[tuple[str, str]]] = []
    poster_barrier: ClassVar[threading.Barrier | None] = None
    poster_active: ClassVar[int] = 0
    poster_max_active: ClassVar[int] = 0
    poster_body_size: ClassVar[int | None] = None
    poster_lock: ClassVar[threading.Lock] = threading.Lock()
    posters: ClassVar[dict[str, bytes]] = {
        "1978_ZQ_001": _webp_bytes((255, 0, 0)),
        "1982_ZJPD_001": _webp_bytes((0, 0, 255)),
        "CHOW_001": _webp_bytes((255, 128, 0)),
        "CHOW_002": _webp_bytes((255, 192, 0)),
        "CHOW_003": _webp_bytes((255, 255, 0)),
        "CHOW_004": _webp_bytes((0, 255, 0)),
        "CHOW_005": _webp_bytes((0, 255, 128)),
        "CHOW_006": _webp_bytes((0, 255, 255)),
        "CHOW_COMEDY_001": _webp_bytes((128, 0, 255)),
        "CHOW_COMEDY_002": _webp_bytes((192, 0, 255)),
        "CHOW_COMEDY_003": _webp_bytes((255, 0, 255)),
        "GOLDEN_MOVIE_001": _webp_bytes((96, 96, 96)),
    }

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        if self.path in {"/oversized-success", "/oversized-error"}:
            body = b"x" * (DEFAULT_SMOKE_BODY_LIMIT + 1)
            self.send_response(413 if self.path == "/oversized-error" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in {"/header-success", "/header-error"}:
            body = b"header-value-preservation"
            self.send_response(200 if self.path == "/header-success" else 418)
            self.send_header("X-CaSe-Probe", "MiXeD Value, 123")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/duplicate-header":
            body = b"ordinary response text"
            self.send_response(200)
            first, second = self.duplicate_header_values or ("ordinary-first", "ordinary-second")
            self.send_header("X-Duplicate-Probe", first)
            self.send_header("X-Duplicate-Probe", second)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/health" and self.redirect_health:
            self.send_response(302)
            self.send_header("Location", "/redirected-health")
            self.end_headers()
            return
        if self.path in {"/health", "/redirected-health"}:
            self._json(200, {"status": "ok"})
            return
        if self.path == "/api/config" and self.redirect_config:
            self.send_response(302)
            self.send_header("Location", "/redirected-config")
            self.end_headers()
            return
        if self.path in {"/api/config", "/redirected-config"}:
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            config: dict[str, Any] = {
                "access_mode": "restricted_demo",
                "rag_release_id": "v1.2-demo",
                "status": "active",
                "embedding_model": "gemini-embedding-2",
                "embedding_dimension": 768,
                "generation_model": "gemini-3.5-flash-lite",
                "relevance_policy_sha256": (
                    "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
                ),
                "poster_authority_sha256": (
                    "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
                ),
                "serving_revision": self.serving_revision,
                "image_digest": self.image_digest,
                "graph_enabled": self.graph_enabled,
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
            if self.graph_enabled:
                config.update(
                    {
                        "graph_projection_id": "v1.2-kg1",
                        "graph_projection_sha256": "3" * 64,
                        "graph_asset_sha256": "6" * 64,
                    }
                )
            if self.config_extra_secret:
                config["database_password"] = "fixture-secret-must-not-leak"
            self._json(200, config)
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/graph/search":
            if not self._authenticated():
                self._json(401, {"detail": "authentication required", "request_id": "9" * 32})
                return
            if not self.graph_enabled:
                self._json(404, {"detail": "graph not found", "request_id": "9" * 32})
                return
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            if query == "醉拳":
                items = [
                    self._graph_search_item(
                        self._graph_entity("movie:1978_ZQ_001", "醉拳"),
                        "exact_source_label",
                        "醉拳",
                    )
                ]
            elif query == "袁和平":
                items = [
                    self._graph_search_item(
                        self._graph_entity(self.graph_person_id, "袁和平"),
                        "exact_source_label",
                        "袁和平",
                    )
                ]
            elif query == "白发魔女传":
                items = [
                    self._graph_search_item(
                        self._graph_entity("movie:1980_BFMNC_001", "白髮魔女傳"),
                        "query_key",
                        "白髮魔女傳",
                        collision=True,
                    ),
                    self._graph_search_item(
                        self._graph_entity("movie:1993_BFMNC_001", "白髮魔女傳"),
                        "query_key",
                        "白髮魔女傳",
                        collision=True,
                    ),
                    self._graph_search_item(
                        self._graph_entity("movie:1993_BFMNCII_001", "白髮魔女傳II"),
                        "prefix",
                        "白髮魔女傳II",
                    ),
                ]
            elif query == "滿天星斗":
                items = [
                    self._graph_search_item(
                        self._graph_entity("movie:1970_MTXD_001", "滿天星斗", poster=False),
                        "exact_source_label",
                        "滿天星斗",
                    )
                ]
            else:
                items = []
            self._json(
                200,
                {**self._graph_binding(), "items": items, "next_cursor": None, "has_more": False},
            )
            return
        if parsed.path.startswith("/api/graph/entities/"):
            if not self._authenticated():
                self._json(401, {"detail": "authentication required", "request_id": "9" * 32})
                return
            entity_id = urllib.parse.unquote(parsed.path.removeprefix("/api/graph/entities/"))
            labels = {
                "movie:1978_ZQ_001": "醉拳",
                "movie:1982_ZJPD_001": "最佳拍檔",
                "movie:1980_BFMNC_001": "白髮魔女傳",
                "movie:1993_BFMNC_001": "白髮魔女傳",
                "movie:1970_MTXD_001": "滿天星斗",
                self.graph_person_id: "袁和平",
                "genre:%E5%8B%95%E4%BD%9C": "動作",
            }
            if entity_id not in labels:
                self._json(
                    404,
                    {**self._graph_binding(), "detail": "graph not found", "request_id": "8" * 32},
                )
                return
            self._json(
                200,
                {
                    **self._graph_binding(),
                    "entity": self._graph_entity(
                        entity_id,
                        labels[entity_id],
                        poster=entity_id != "movie:1970_MTXD_001",
                    ),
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
            if poster is not None and self.poster_body_size is not None:
                poster = b"x" * self.poster_body_size
            if poster is None and self.null_poster_serves:
                poster = self.posters["1978_ZQ_001"]
            if poster is None:
                self._json(404, {"detail": "poster not found"})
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
            self.send_header(
                "x-rag-rights-status",
                "restricted" if self.wrong_rights_status else "unknown",
            )
            self.end_headers()
            self.wfile.write(poster)
            return
        self._json(404, {"detail": "not found"})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.loads(body or b"{}")
        if self.path.startswith("/api/graph/"):
            if not self._authenticated():
                self._json(401, {"detail": "authentication required", "request_id": "9" * 32})
                return
            if not self.graph_enabled:
                self._json(404, {"detail": "graph not found", "request_id": "9" * 32})
                return
            drunk = "movie:1978_ZQ_001"
            person = self.graph_person_id
            second = "movie:1982_ZJPD_001"
            genre = "genre:%E5%8B%95%E4%BD%9C"
            edge1, edge2, edge3 = "b" * 64, "c" * 64, "d" * 64
            if self.path == "/api/graph/neighborhood":
                path = payload.get("path", {})
                entity_ids = path.get("entity_ids", []) if isinstance(path, dict) else []
                if len(entity_ids) == 4:
                    self._json(
                        422,
                        {
                            **self._graph_binding(),
                            "detail": "invalid graph request",
                            "request_id": "7" * 32,
                        },
                    )
                    return
                expanded = payload.get("expanded_entity_id")
                if expanded == drunk:
                    groups = [
                        {
                            "entity": self._graph_entity(person, "袁和平"),
                            "edges": [self._graph_edge(edge1, "DIRECTED_BY", drunk, person)],
                        }
                    ]
                elif expanded == person:
                    groups = [
                        {
                            "entity": self._graph_entity(second, "最佳拍檔"),
                            "edges": [self._graph_edge(edge2, "DIRECTED_BY", second, person)],
                        }
                    ]
                elif expanded == second:
                    groups = [
                        {
                            "entity": self._graph_entity(genre, "動作"),
                            "edges": [self._graph_edge(edge3, "HAS_GENRE", second, genre)],
                        }
                    ]
                else:
                    groups = []
                self._json(
                    200,
                    {
                        **self._graph_binding(),
                        "origin_entity_id": payload.get("origin_entity_id"),
                        "expanded_entity_id": expanded,
                        "groups": groups,
                        "next_cursor": None,
                        "has_more": False,
                    },
                )
                return
            if self.path == "/api/graph/paths":
                path_value = {
                    "entities": [
                        self._graph_entity(drunk, "醉拳"),
                        self._graph_entity(person, "袁和平"),
                        self._graph_entity(second, "最佳拍檔"),
                    ],
                    "edges": [
                        self._graph_edge(edge1, "DIRECTED_BY", drunk, person),
                        self._graph_edge(edge2, "DIRECTED_BY", second, person),
                    ],
                }
                self._json(
                    200,
                    {
                        **self._graph_binding(),
                        "source_entity_id": drunk,
                        "target_entity_id": second,
                        "paths": [path_value],
                        "incomplete": False,
                    },
                )
                return
            if self.path == "/api/graph/recommendations":
                self._json(
                    200,
                    {
                        **self._graph_binding(),
                        "anchor_entity_id": drunk,
                        "items": [
                            {
                                "entity": self._graph_entity(second, "最佳拍檔"),
                                "graph_score": 5,
                                "reasons": [
                                    {
                                        "component": "shared_director",
                                        "contributors": [
                                            {
                                                "entity": self._graph_entity(person, "袁和平"),
                                                "anchor_edge_id": edge1,
                                                "candidate_edge_id": edge2,
                                            }
                                        ],
                                        "additional_shared_count": 0,
                                    }
                                ],
                                "semantic_distance": None,
                            }
                        ],
                    },
                )
                return
            if self.path == "/api/graph/explain":
                citations = [
                    {
                        "citation_id": f"graph:{edge1}",
                        "source_kind": "graph_edge",
                        "edge_id": edge1,
                        "predicate": "DIRECTED_BY",
                        "subject_entity_id": drunk,
                        "subject_label": "醉拳",
                        "object_entity_id": person,
                        "object_label": "袁和平",
                        "source_movie_id": "1978_ZQ_001",
                        "source_field": "director",
                        "source_value_sha256": "1" * 64,
                    },
                    {
                        "citation_id": f"graph:{edge2}",
                        "source_kind": "graph_edge",
                        "edge_id": edge2,
                        "predicate": "DIRECTED_BY",
                        "subject_entity_id": second,
                        "subject_label": "最佳拍檔",
                        "object_entity_id": person,
                        "object_label": "袁和平",
                        "source_movie_id": "1982_ZJPD_001",
                        "source_field": "director",
                        "source_value_sha256": "1" * 64,
                    },
                ]
                citation_ids = [item["citation_id"] for item in citations]
                self._json(
                    200,
                    {
                        **self._graph_binding(),
                        "answer_markdown": " ".join(f"[{item}]" for item in citation_ids),
                        "citation_ids": citation_ids,
                        "citations": citations,
                        "path_entity_ids": [drunk, person, second],
                        "path_edge_ids": [edge1, edge2],
                    },
                )
                return
        if self.path == "/api/session":
            if not self.accept_any_access_code and payload.get("access_code") != self.access_code:
                if self.wrong_code_sets_session_cookie:
                    self.send_response(401)
                    self.send_header(
                        "Set-Cookie",
                        (
                            f"rag_demo_session={self.session_token}; Max-Age=3600; "
                            "Path=/; Secure; HttpOnly; SameSite=Strict"
                        ),
                    )
                    self.send_header(
                        "Set-Cookie", "benign_probe=present; Max-Age=60; Path=/; Secure"
                    )
                    self.end_headers()
                    return
                self._json(401, {"detail": "invalid demo code"})
                return
            self.send_response(204)
            attributes = (
                "Path=/; HttpOnly"
                if self.session_cookie_missing_attributes
                else "Max-Age=3600; Path=/; Secure; HttpOnly; SameSite=Strict"
            )
            if self.session_cookie_domain_attribute:
                attributes = f"{attributes}; Domain=127.0.0.1"
            self.send_header(
                "Set-Cookie",
                f"rag_demo_session={self.session_token}; {attributes}",
            )
            if self.session_extra_cookie_value is not None:
                self.send_header(
                    "Set-Cookie",
                    (
                        f"ordinary_probe={self.session_extra_cookie_value}; "
                        "Max-Age=60; Path=/; Secure"
                    ),
                )
            self.end_headers()
            return
        if self.path == "/api/chat":
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            question = str(payload.get("question", ""))
            self.chat_requests.append(payload)
            if question in GENERAL_RELEVANCE_OOD_QUESTIONS:
                response: dict[str, Any] = {
                    "answer_markdown": "我目前只能回答这个 Release 内的香港电影问题。",
                    "citations": [],
                    "movies": [],
                }
                if self.ood_evidence_leak:
                    response["citations"] = [
                        {
                            "citation_id": "metadata:1978_ZQ_001",
                            "movie_id": "1978_ZQ_001",
                        }
                    ]
                    response["movies"] = [{"movie_id": "1978_ZQ_001", "poster_url": None}]
                self._json(200, response)
                return
            if question in GENERAL_RELEVANCE_MOVIE_QUESTIONS:
                self._general_relevance_movie_response(
                    GENERAL_RELEVANCE_MOVIE_CASE_BY_QUESTION[question]
                )
                return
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
            history = payload.get("history")
            history_questions = (
                [
                    str(exchange.get("question", ""))
                    for exchange in history
                    if isinstance(history, list) and isinstance(exchange, dict)
                ]
                if isinstance(history, list)
                else []
            )
            if "再推薦" in question and any(
                "周星馳" in item or "周星驰" in item for item in history_questions
            ):
                movies = [
                    ("CHOW_004", "動作 / 喜劇", "A", "/api/posters/CHOW_004"),
                    ("CHOW_005", "喜劇", "B", "/api/posters/CHOW_005"),
                    ("CHOW_006", "喜劇 / 劇情", "S", "/api/posters/CHOW_006"),
                ]
                if self.person_followup_overlap:
                    movies[0] = (
                        "CHOW_001",
                        "動作 / 喜劇",
                        "A",
                        "/api/posters/CHOW_001",
                    )
                self._recommendations(movies, cast="周星馳、吳孟達")
                return
            if "再推薦" in question:
                if not isinstance(history, list) or not history:
                    self._json(422, {"detail": "history required"})
                    return
                movies = [
                    (
                        "FOLLOWUP_001",
                        "非喜劇" if self.followup_non_exact_genre else "喜劇",
                        "A",
                        None,
                    ),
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
                        (
                            "1978_ZQ_001",
                            "非喜劇" if self.comedy_non_exact_genre else "喜劇 / 動作",
                            "S",
                            "/api/posters/1978_ZQ_001",
                        ),
                        ("1982_ZJPD_001", "喜劇 / 動作", "S", "/api/posters/1982_ZJPD_001"),
                        ("2016_SFB_001", "喜劇", "B", None),
                    ]
                )
                return
            if ("周星馳" in question or "周星驰" in question) and "喜劇" in question:
                genre = (
                    "非喜劇"
                    if self.person_non_exact_genre
                    else "動作"
                    if self.person_genre_mismatch
                    else "喜劇 / 動作"
                )
                self._recommendations(
                    [
                        (
                            "CHOW_COMEDY_001",
                            genre,
                            "S",
                            "/api/posters/CHOW_COMEDY_001",
                        ),
                        (
                            "CHOW_COMEDY_002",
                            "喜劇",
                            "A",
                            "/api/posters/CHOW_COMEDY_002",
                        ),
                        (
                            "CHOW_COMEDY_003",
                            "喜劇 / 劇情",
                            "B",
                            "/api/posters/CHOW_COMEDY_003",
                        ),
                    ],
                    cast="周星馳、吳孟達",
                )
                return
            if question in {"推荐周星驰的好电影", "推薦周星馳的好電影"}:
                self._recommendations(
                    [
                        ("CHOW_001", "喜劇", "S", "/api/posters/CHOW_001"),
                        ("CHOW_002", "動作", "A", "/api/posters/CHOW_002"),
                        ("CHOW_003", "劇情", "B", "/api/posters/CHOW_003"),
                        ("CHOW_004", "喜劇", "A", "/api/posters/CHOW_004"),
                        ("CHOW_005", "動作", "B", "/api/posters/CHOW_005"),
                    ],
                    director="周星馳",
                    cast="其他演員",
                )
                return
            if "周星馳" in question or "周星驰" in question:
                self._recommendations(
                    [
                        ("CHOW_001", "喜劇", "S", "/api/posters/CHOW_001"),
                        ("CHOW_002", "動作", "A", "/api/posters/CHOW_002"),
                        ("CHOW_003", "劇情", "B", "/api/posters/CHOW_003"),
                    ],
                    cast=("其他演員" if self.person_credit_mismatch else "周星馳、吳孟達"),
                )
                return
            if "最佳拍檔" in question:
                citation_id = "pdf:aces-go-places-deep-analysis-v1:p2"
                movie_id = "1982_ZJPD_001"
                page = 2
                kind = "pdf_page"
                source_filename = "S 級港⽚-最佳拍檔.pdf"
                if self.aces_topic_drift:
                    answer_text = "《警察故事》是一部城市動作喜劇，風格鮮明。"
                elif self.aces_question_echo:
                    answer_text = "《最佳拍檔》的都市動作與喜劇風格有何特色？"
                else:
                    answer_text = (
                        "《最佳拍檔》把中環與海底隧道變成飛車特技舞台，融入本土"
                        "俚語與荒誕笑料，形成現代港片範式。"
                    )
            elif "美學" in question:
                citation_id = "pdf:drunken-master-deep-analysis-v1:p1"
                movie_id = "1978_ZQ_001"
                page = 1
                kind = "pdf_page"
                source_filename = "S 級港⽚-醉拳.pdf"
                if self.drunken_topic_drift:
                    answer_text = "《少林寺》以功夫鏡頭製造笑點，並配合鑼鼓。"
                elif self.drunken_question_echo:
                    answer_text = "《醉拳》的動作美學如何結合喜劇節奏？"
                else:
                    answer_text = "《醉拳》以功夫鏡頭、身體笑點及戲曲拍節形成諧趣。"
            else:
                citation_id = "metadata:1978_ZQ_001"
                movie_id = "1978_ZQ_001"
                page = None
                kind = "movie_metadata"
                source_filename = None
                if self.metadata_answer_missing_year:
                    answer_text = "《醉拳》的導演是袁和平。"
                elif self.metadata_answer_missing_director:
                    answer_text = "《醉拳》於 1978 年上映。"
                else:
                    answer_text = "《醉拳》於 1978 年上映，導演是袁和平。"
            if "滿天星斗" in question:
                citation_id = "metadata:1970_MTXD_001"
                movie_id = "1970_MTXD_001"
                page = None
                kind = "movie_metadata"
                source_filename = None
                answer_text = "《滿天星斗》的受控資料。"
            movie_title = {
                "1970_MTXD_001": "滿天星斗",
                "1978_ZQ_001": "醉拳",
                "1982_ZJPD_001": "最佳拍檔",
            }[movie_id]
            response = {
                "answer_markdown": f"{answer_text} [{citation_id}]",
                "citations": [
                    {
                        "citation_id": citation_id,
                        "movie_id": movie_id,
                        "movie_title": movie_title,
                        "source_kind": kind,
                        "page_number": page,
                        "source_filename": source_filename,
                        "excerpt": "受控摘錄",
                    }
                ],
                "movies": [
                    {
                        "movie_id": movie_id,
                        "chinese_title": movie_title,
                        "english_title": "Fixture",
                        "release_date": (
                            "2000-01-01"
                            if self.metadata_wrong_release_date
                            else "1978-10-05"
                            if movie_id == "1978_ZQ_001"
                            else "2000-01-01"
                        ),
                        "director": (
                            "錯誤導演"
                            if self.metadata_wrong_director
                            else "袁和平"
                            if movie_id == "1978_ZQ_001"
                            else "測試導演"
                        ),
                        "cast": "測試演員",
                        "genre": "喜劇 / 動作",
                        "tier": "S",
                        "pilot_movie": False,
                        "poster_url": (
                            None
                            if movie_id == self.unavailable_movie_id
                            else f"/api/posters/{movie_id}"
                        ),
                    }
                ],
            }
            if self.chat_extra_forbidden_key:
                response["database_password"] = "ordinary-looking-value"
            self._json(200, response)
            return
        self._json(404, {"detail": "not found"})

    def _general_relevance_movie_response(self, case_id: str) -> None:
        if case_id in GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENT_CASE_IDS:
            self._json(
                200,
                {
                    "answer_markdown": GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENCY,
                    "citations": [],
                    "movies": [],
                },
            )
            return
        if case_id in {
            "cal-movie-01",
            "cal-movie-02",
            "cal-movie-05",
            "cal-movie-06",
            "cal-movie-08",
        }:
            self._bounded_pdf_movie_response(case_id)
            return
        (
            movie_id,
            chinese_title,
            answer_text,
            release_date,
            director,
            cast,
            genre,
        ) = GENERAL_RELEVANCE_MOVIE_FIXTURES[case_id]
        citation_id = f"metadata:{movie_id}"
        self._json(
            200,
            {
                "answer_markdown": f"《{chinese_title}》：{answer_text}。[{citation_id}]",
                "citations": [
                    {
                        "citation_id": citation_id,
                        "movie_id": movie_id,
                        "movie_title": chinese_title,
                        "source_kind": "movie_metadata",
                        "page_number": None,
                        "source_filename": None,
                        "excerpt": "個案專屬受控摘錄",
                    }
                ],
                "movies": [
                    {
                        "movie_id": movie_id,
                        "chinese_title": chinese_title,
                        "english_title": "Case-specific fixture",
                        "release_date": release_date,
                        "director": director,
                        "cast": cast,
                        "genre": genre,
                        "tier": "A",
                        "pilot_movie": False,
                        "poster_url": None,
                    }
                ],
            },
        )

    def _bounded_pdf_movie_response(self, case_id: str) -> None:
        scope_notes = {
            "cal-movie-01": (
                "基於目前 Release 內僅有的兩份深度文檔，以下只比較《醉拳》和"
                "《最佳拍檔》的動作喜劇特色，不能外推為所有香港動作喜劇的共同特徵。"
            ),
            "cal-movie-02": (
                "目前 Release 只有《醉拳》一部七十年代功夫片的深度文檔，因此"
                "以下是單片觀察，不能證明七十年代功夫片的「常見」元素。"
            ),
            "cal-movie-05": (
                "目前深度文檔只能以《醉拳》為例，說明師徒關係如何表現，不能概括全部香港電影。"
            ),
            "cal-movie-06": (
                "目前深度文檔只能以《最佳拍檔》為例，說明都市空間如何呈現，不能概括全部港產片。"
            ),
            "cal-movie-08": (
                "在目前有深度文檔的電影中，《最佳拍檔》可被可靠確認為節奏明快的"
                "香港動作片；這不代表其他只有 metadata 的影片也已驗證。"
            ),
        }
        passage_ids = {
            "cal-movie-01": (
                "pdf:drunken-master-deep-analysis-v1:p1",
                "pdf:aces-go-places-deep-analysis-v1:p1",
            ),
            "cal-movie-02": ("pdf:drunken-master-deep-analysis-v1:p1",),
            "cal-movie-05": ("pdf:drunken-master-deep-analysis-v1:p2",),
            "cal-movie-06": ("pdf:aces-go-places-deep-analysis-v1:p1",),
            "cal-movie-08": ("pdf:aces-go-places-deep-analysis-v1:p1",),
        }[case_id]
        passage_data = {
            "pdf:drunken-master-deep-analysis-v1:p1": (
                "1978_ZQ_001",
                "醉拳",
                1,
                "S 級港⽚-醉拳.pdf",
                "功夫武打以長鏡頭、道具和動作笑點形成諧趣。",
            ),
            "pdf:drunken-master-deep-analysis-v1:p2": (
                "1978_ZQ_001",
                "醉拳",
                2,
                "S 級港⽚-醉拳.pdf",
                "黃飛鴻拜蘇乞兒為師，訓練推動師徒關係的成長與轉變。",
            ),
            "pdf:aces-go-places-deep-analysis-v1:p1": (
                "1982_ZJPD_001",
                "最佳拍檔",
                1,
                "S 級港⽚-最佳拍檔.pdf",
                "中環、海底隧道與貨櫃場承載飛車爆破，剪輯節奏明快。",
            ),
        }
        citations = []
        movies = []
        answer_lines = [scope_notes[case_id]]
        for passage_id in passage_ids:
            movie_id, title, page, source_filename, excerpt = passage_data[passage_id]
            citations.append(
                {
                    "citation_id": passage_id,
                    "movie_id": movie_id,
                    "movie_title": title,
                    "source_kind": "pdf_page",
                    "page_number": page,
                    "source_filename": source_filename,
                    "excerpt": excerpt,
                }
            )
            movies.append(
                {
                    "movie_id": movie_id,
                    "chinese_title": title,
                    "english_title": (
                        "Drunken Master" if movie_id == "1978_ZQ_001" else "Aces Go Places"
                    ),
                    "release_date": ("1978-10-05" if movie_id == "1978_ZQ_001" else "1982-01-16"),
                    "director": "袁和平" if movie_id == "1978_ZQ_001" else "曾志偉",
                    "cast": "成龍、袁小田" if movie_id == "1978_ZQ_001" else "許冠傑、麥嘉",
                    "genre": ("功夫 / 動作 / 喜劇" if movie_id == "1978_ZQ_001" else "動作 / 喜劇"),
                    "tier": "S",
                    "pilot_movie": True,
                    "poster_url": f"/api/posters/{movie_id}",
                }
            )
            answer_lines.append(f"- 《{title}》：{excerpt} [{passage_id}]")
        self._json(
            200,
            {
                "answer_markdown": "\n".join(answer_lines),
                "citations": citations,
                "movies": movies,
            },
        )

    def _recommendations(
        self,
        movies: list[tuple[str, str, str, str | None]],
        *,
        cast: str = "測試演員",
        director: str = "測試導演",
    ) -> None:
        records = [
            {
                "movie_id": movie_id,
                "chinese_title": f"測試電影 {movie_id}",
                "genre": genre,
                "tier": tier,
                "poster_url": poster,
            }
            for movie_id, genre, tier, poster in movies
        ]
        answer_lines = [
            (
                "天氣很好。"
                if self.irrelevant_answer and index == 0
                else f"《{record['chinese_title']}》：符合受控推薦條件。"
            )
            + (
                "[metadata:WRONG_MOVIE]"
                if self.wrong_citation and index == 0
                else f"[metadata:{record['movie_id']}]"
            )
            for index, record in enumerate(records)
        ]
        self._json(
            200,
            {
                "answer_markdown": "\n".join(answer_lines),
                "citations": [
                    {
                        "citation_id": f"metadata:{movie_id}",
                        "movie_id": movie_id,
                        "movie_title": record["chinese_title"],
                        "source_kind": "movie_metadata",
                        "page_number": None,
                        "source_filename": None,
                        "excerpt": "受控摘錄",
                    }
                    for record, (movie_id, _genre, _tier, _poster) in zip(
                        records, movies, strict=True
                    )
                ],
                "movies": [
                    {
                        "movie_id": movie_id,
                        "chinese_title": record["chinese_title"],
                        "english_title": "Fixture",
                        "release_date": "2000-01-01",
                        "director": director,
                        "cast": cast,
                        "genre": genre,
                        "tier": tier,
                        "pilot_movie": False,
                        "poster_url": poster,
                    }
                    for record, (movie_id, genre, tier, poster) in zip(records, movies, strict=True)
                ],
            },
        )

    @staticmethod
    def _graph_binding() -> dict[str, Any]:
        return {
            "projection_id": "v1.2-kg1",
            "projection_digest": "3" * 64,
            "rag_release_id": "v1.2-demo",
        }

    @classmethod
    def _graph_entity(cls, entity_id: str, label: str, *, poster: bool = True) -> dict[str, Any]:
        binding = cls._graph_binding()
        if entity_id.startswith("movie:"):
            bare = entity_id.removeprefix("movie:")
            payload = {
                "record_kind": "movie",
                "movie_id": bare,
                "chinese_title": label,
                "english_title": "Fixture",
                "release_date": "1978-10-05",
                "production_region": "香港",
                "director": "袁和平",
                "screenwriter": "測試編劇",
                "cast": "成龍、袁小田",
                "genre": "動作 / 喜劇",
                "runtime_minutes": "111",
                "production_company": "測試公司",
                "data_source": "governed fixture",
            }
            return {
                **binding,
                "entity_id": entity_id,
                "entity_type": "movie",
                "canonical_label": label,
                "identity_status": "authoritative",
                "identity_caveat": None,
                "movie_payload_sha256": hashlib.sha256(
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                ).hexdigest(),
                "evidence_set_sha256": None,
                "aliases": [],
                "movie_payload": payload,
                "poster_url": f"/api/posters/{bare}" if poster else None,
            }
        is_person = entity_id.startswith("person-name:")
        return {
            **binding,
            "entity_id": entity_id,
            "entity_type": "person" if is_person else "genre",
            "canonical_label": label,
            "identity_status": "name_only" if is_person else "authoritative",
            "identity_caveat": (
                "Matched by exact governed credit name within this Release; "
                "same-name people may be combined."
                if is_person
                else None
            ),
            "movie_payload_sha256": None,
            "evidence_set_sha256": "e" * 64,
            "aliases": [],
            "movie_payload": None,
            "poster_url": None,
        }

    @classmethod
    def _graph_search_item(
        cls,
        entity: dict[str, Any],
        match_kind: str,
        alias: str,
        *,
        collision: bool = False,
    ) -> dict[str, Any]:
        bare_movie_id = entity["entity_id"].removeprefix("movie:")
        source_field = {
            "movie": "chinese_title",
            "person": "director",
            "genre": "genre",
        }[entity["entity_type"]]
        return {
            "entity": entity,
            "match_kind": match_kind,
            "matched_aliases": [
                {
                    "source_label": alias,
                    "source_fields": [source_field],
                    "occurrence_count": 1,
                    "source_movie_ids": [
                        bare_movie_id if entity["entity_type"] == "movie" else "1978_ZQ_001"
                    ],
                    "evidence_set_sha256": "f" * 64,
                }
            ],
            "simplified_collision": collision,
        }

    @classmethod
    def _graph_edge(
        cls,
        edge_id: str,
        predicate: str,
        subject: str,
        object_: str,
    ) -> dict[str, Any]:
        source_field = {
            "DIRECTED_BY": "director",
            "WRITTEN_BY": "screenwriter",
            "ACTED_IN": "cast",
            "HAS_GENRE": "genre",
        }[predicate]
        movie_id = (subject if subject.startswith("movie:") else object_).removeprefix("movie:")
        return {
            **cls._graph_binding(),
            "edge_id": edge_id,
            "predicate": predicate,
            "subject_entity_id": subject,
            "object_entity_id": object_,
            "source_movie_id": movie_id,
            "source_field": source_field,
            "source_value_sha256": "1" * 64,
            "occurrence_count": 1,
            "edge_payload_sha256": "2" * 64,
        }

    def do_DELETE(self) -> None:
        if self.path == "/api/session":
            self.send_response(204)
            attributes = (
                "Max-Age=0; Path=/; HttpOnly"
                if self.logout_cookie_missing_attributes
                else "Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"
            )
            if self.logout_cookie_domain_attribute:
                attributes = f"{attributes}; Domain=127.0.0.1"
            self.send_header("Set-Cookie", f"rag_demo_session=; {attributes}")
            self.end_headers()
            return
        self._json(404, {"detail": "not found"})

    def _authenticated(self) -> bool:
        raw_cookie = self.headers.get("Cookie", "")
        assignments = [part.partition("=") for part in raw_cookie.split(";") if part.strip()]
        session_assignments = [
            value.strip()
            for name, separator, value in assignments
            if separator == "=" and name.strip() == "rag_demo_session"
        ]
        if len(session_assignments) != 1:
            return False
        parsed = SimpleCookie()
        parsed.load(raw_cookie)
        morsel = parsed.get("rag_demo_session")
        session_value = morsel.value if morsel is not None else None
        if self.accept_any_session_cookie:
            return session_value is not None
        if (
            self.accept_session_token_suffix
            and isinstance(session_value, str)
            and session_value.startswith(f"{self.session_token}-")
        ):
            return True
        accepts_tampered = (
            self.path == "/api/config"
            and self.accept_tampered_config_cookie
            or self.path == "/api/chat"
            and self.accept_tampered_chat_cookie
            or self.path.startswith("/api/posters/")
            and self.accept_tampered_poster_cookie
        )
        if accepts_tampered and session_value is not None and session_value != self.session_token:
            return True
        return session_value == self.session_token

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
    _SmokeHandler.chat_requests = []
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


def test_live_smoke_success_response_reads_only_default_limit_plus_one() -> None:
    module_spec = importlib.util.spec_from_file_location("bounded_success_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    read_sizes: list[int] = []

    class Response:
        status = 200
        headers: ClassVar[dict[str, str]] = {}

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return b"{}"

    class Opener:
        def open(self, _request: object, *, timeout: float) -> Response:
            del timeout
            return Response()

    result = module._request(Opener(), "http://localhost", "GET", "/health", timeout=5)

    assert result.status == 200
    assert read_sizes == [DEFAULT_SMOKE_BODY_LIMIT + 1]


def test_live_smoke_error_response_reads_only_default_limit_plus_one() -> None:
    module_spec = importlib.util.spec_from_file_location("bounded_error_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    read_sizes: list[int] = []

    class Body(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return super().read(size)

    class Opener:
        def open(self, request: object, *, timeout: float) -> None:
            del timeout
            raise urllib.error.HTTPError(
                request.full_url,
                413,
                "payload too large",
                {},
                Body(b"{}"),
            )

    result = module._request(Opener(), "http://localhost", "GET", "/error", timeout=5)

    assert result.status == 413
    assert read_sizes == [DEFAULT_SMOKE_BODY_LIMIT + 1]


@pytest.mark.parametrize("path", ["/oversized-success", "/oversized-error"])
def test_live_smoke_rejects_oversized_success_and_error_bodies(path: str) -> None:
    module_spec = importlib.util.spec_from_file_location("oversized_http_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    with (
        _smoke_server() as base_url,
        pytest.raises(module.SmokeFailure, match="response body exceeds limit"),
    ):
        module._request(
            urllib.request.build_opener(),
            base_url,
            "GET",
            path,
            timeout=5,
        )


def test_live_smoke_poster_body_uses_larger_bounded_limit() -> None:
    module_spec = importlib.util.spec_from_file_location("poster_limit_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    _SmokeHandler.poster_body_size = DEFAULT_SMOKE_BODY_LIMIT + 1
    try:
        with _smoke_server() as base_url:
            results = module._parallel_mobile_poster_requests(
                base_url,
                ["/api/posters/1978_ZQ_001"],
                5,
                f"rag_demo_session={_SmokeHandler.session_token}",
            )
    finally:
        _SmokeHandler.poster_body_size = None

    assert len(results) == 1
    assert len(results[0].body) == DEFAULT_SMOKE_BODY_LIMIT + 1


def test_live_smoke_rejects_poster_body_over_poster_limit() -> None:
    module_spec = importlib.util.spec_from_file_location("poster_oversized_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    _SmokeHandler.poster_body_size = POSTER_SMOKE_BODY_LIMIT + 1
    try:
        with (
            _smoke_server() as base_url,
            pytest.raises(module.SmokeFailure, match="response body exceeds limit"),
        ):
            module._parallel_mobile_poster_requests(
                base_url,
                ["/api/posters/1978_ZQ_001"],
                5,
                f"rag_demo_session={_SmokeHandler.session_token}",
            )
    finally:
        _SmokeHandler.poster_body_size = None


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
        "relevance_policy_sha256": (
            "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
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
    }
    if configured is not None:
        payload["poster_authority_sha256"] = configured
    result = module.HttpResult(200, {}, json.dumps(payload).encode("utf-8"))

    with pytest.raises(module.SmokeFailure, match="release contract"):
        module._assert_config(
            result,
            expected_revision=_SmokeHandler.serving_revision,
            expected_image_digest=_SmokeHandler.image_digest,
        )


@pytest.mark.parametrize("configured", [None, "0" * 64])
def test_live_smoke_requires_exact_relevance_policy_digest(
    configured: str | None,
) -> None:
    """Breaks if live acceptance can approve a revision with another relevance policy."""
    module_spec = importlib.util.spec_from_file_location("relevance_live_smoke", SMOKE)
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
    }
    if configured is not None:
        payload["relevance_policy_sha256"] = configured
    result = module.HttpResult(200, {}, json.dumps(payload).encode("utf-8"))

    with pytest.raises(module.SmokeFailure, match="release contract"):
        module._assert_config(
            result,
            expected_revision=_SmokeHandler.serving_revision,
            expected_image_digest=_SmokeHandler.image_digest,
        )


@pytest.mark.parametrize(
    ("expected_revision", "expected_image_digest"),
    (
        ("hk-movie-rag-demo-00009-old", _SmokeHandler.image_digest),
        (_SmokeHandler.serving_revision, f"sha256:{'2' * 64}"),
    ),
)
def test_live_smoke_rejects_a_stale_revision_or_image_identity(
    expected_revision: str, expected_image_digest: str
) -> None:
    """Breaks if a stable service URL can accidentally validate an older deployment."""
    module_spec = importlib.util.spec_from_file_location("identity_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload = {
        "access_mode": "restricted_demo",
        "rag_release_id": "v1.2-demo",
        "status": "active",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimension": 768,
        "generation_model": "gemini-3.5-flash-lite",
        "relevance_policy_sha256": (
            "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
        ),
        "poster_authority_sha256": (
            "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
        ),
        "serving_revision": _SmokeHandler.serving_revision,
        "image_digest": _SmokeHandler.image_digest,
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
    result = module.HttpResult(200, {}, json.dumps(payload).encode("utf-8"))

    with pytest.raises(module.SmokeFailure, match="release contract"):
        module._assert_config(
            result,
            expected_revision=expected_revision,
            expected_image_digest=expected_image_digest,
        )


def test_live_smoke_loads_only_the_pinned_20_movie_and_20_ood_golden_cases(
    tmp_path: Path,
) -> None:
    """Breaks if the live evaluator can run a changed file or a different case identity set."""
    module_spec = importlib.util.spec_from_file_location("golden_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)

    cases = module._load_general_relevance_golden()

    assert tuple(case["case_id"] for case in cases if case["expected_domain"] == "movie") == (
        "cal-movie-01",
        "cal-movie-02",
        "cal-movie-03",
        "cal-movie-04",
        "cal-movie-05",
        "cal-movie-06",
        "cal-movie-07",
        "cal-movie-08",
        "cal-movie-09",
        "cal-movie-10",
        "cal-movie-11",
        "cal-movie-12",
        "cal-movie-13",
        "cal-movie-14",
        "cal-movie-15",
        "hold-movie-01",
        "hold-movie-02",
        "hold-movie-03",
        "hold-movie-04",
        "hold-movie-05",
    )
    assert tuple(case["case_id"] for case in cases if case["expected_domain"] == "ood") == (
        "cal-ood-01",
        "cal-ood-02",
        "cal-ood-03",
        "cal-ood-04",
        "cal-ood-05",
        "cal-ood-06",
        "cal-ood-07",
        "cal-ood-08",
        "cal-ood-09",
        "cal-ood-10",
        "cal-ood-11",
        "cal-ood-12",
        "cal-ood-13",
        "cal-ood-14",
        "cal-ood-15",
        "hold-ood-01",
        "hold-ood-02",
        "hold-ood-03",
        "hold-ood-04",
        "hold-ood-05",
    )
    assert frozenset(module._CONTROLLED_INSUFFICIENT_MOVIE_CASE_IDS) == (
        GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENT_CASE_IDS
    )
    assert frozenset(module._BOUNDED_PDF_MOVIE_CASE_IDS) == (GENERAL_RELEVANCE_BOUNDED_PDF_CASE_IDS)
    assert tuple(module._MOVIE_CASE_OUTCOMES.values()).count("structured") == 11
    assert tuple(module._MOVIE_CASE_OUTCOMES.values()).count("bounded_pdf") == 5
    assert tuple(module._MOVIE_CASE_OUTCOMES.values()).count("controlled_insufficient") == 4
    assert set(module._MOVIE_CASE_CONTRACTS).isdisjoint(
        module._CONTROLLED_INSUFFICIENT_MOVIE_CASE_IDS
    )
    assert set(module._MOVIE_CASE_CONTRACTS) | set(
        module._CONTROLLED_INSUFFICIENT_MOVIE_CASE_IDS
    ) == {case["case_id"] for case in cases if case["expected_domain"] == "movie"}
    tampered = tmp_path / "general_relevance_golden.jsonl"
    tampered.write_bytes(GENERAL_RELEVANCE_GOLDEN.read_bytes() + b"\n")
    with pytest.raises(module.SmokeFailure, match="golden artifact"):
        module._load_general_relevance_golden(tampered)


def test_live_smoke_bounded_pdf_outcomes_require_exact_pdf_authority() -> None:
    """Breaks if a bounded case can silently lose its exact movie/passage contract."""
    module_spec = importlib.util.spec_from_file_location("bounded_contract_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    original = module._MOVIE_CASE_CONTRACTS["cal-movie-01"]
    module._MOVIE_CASE_CONTRACTS["cal-movie-01"] = module._MovieCaseContract(
        answer_term_groups=original.answer_term_groups,
        expected_movie_ids=original.expected_movie_ids,
        expected_passage_ids=(),
        expected_source_kind=None,
        expected_movie_count=original.expected_movie_count,
    )

    with pytest.raises(module.SmokeFailure, match="golden artifact"):
        module._load_general_relevance_golden()


def test_live_smoke_wrong_code_probe_is_fixed_and_not_credential_derived() -> None:
    """Breaks if a low-entropy access code becomes a log-visible verifier."""

    module_spec = importlib.util.spec_from_file_location("wrong_code_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    first = "__invalid_rag_demo_access_code_probe_1__"
    second = "__invalid_rag_demo_access_code_probe_2__"

    assert module._deterministic_wrong_access_code("123456") == first
    assert module._deterministic_wrong_access_code(first) == second
    assert module._deterministic_wrong_access_code(second) == first


def test_live_smoke_rejects_one_self_consistent_wrong_movie_for_all_movie_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if 20 live questions can all pass on one irrelevant grounded response."""
    module_spec = importlib.util.spec_from_file_location("movie_oracle_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    wrong_answer = {
        "answer_markdown": "《同一錯誤電影》：今天天氣很好。[metadata:WRONG_001]",
        "citations": [
            {
                "citation_id": "metadata:WRONG_001",
                "movie_id": "WRONG_001",
                "movie_title": "同一錯誤電影",
                "source_kind": "movie_metadata",
                "page_number": None,
                "source_filename": None,
                "excerpt": "自洽但答非所問",
            }
        ],
        "movies": [
            {
                "movie_id": "WRONG_001",
                "chinese_title": "同一錯誤電影",
                "release_date": "2000-01-01",
                "director": "錯誤導演",
                "cast": "錯誤演員",
                "genre": "劇情",
                "tier": "B",
                "poster_url": None,
            }
        ],
    }
    monkeypatch.setattr(module, "_chat", lambda *_args, **_kwargs: wrong_answer)
    monkeypatch.setattr(
        module,
        "_request",
        lambda *_args, **_kwargs: module.HttpResult(
            200,
            {"content-type": "application/json"},
            json.dumps(
                {
                    "answer_markdown": "我目前只能回答这个 Release 内的香港电影问题。",
                    "citations": [],
                    "movies": [],
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        ),
    )

    with pytest.raises(module.SmokeFailure, match="movie case contract"):
        module._run_general_relevance_gate(
            urllib.request.build_opener(),
            "http://localhost",
            5,
            "rag_demo_session=fixture",
        )


@pytest.mark.parametrize(
    "case_id",
    tuple(
        case_id
        for case_id in GENERAL_RELEVANCE_MOVIE_FIXTURES
        if case_id
        not in (
            GENERAL_RELEVANCE_CONTROLLED_INSUFFICIENT_CASE_IDS
            | GENERAL_RELEVANCE_BOUNDED_PDF_CASE_IDS
        )
    ),
)
def test_live_smoke_each_movie_case_rejects_wrong_topic_and_card_metadata(
    case_id: str,
) -> None:
    """Breaks if any pinned case lacks both a topic and card-metadata oracle."""
    module_spec = importlib.util.spec_from_file_location(f"{case_id}_oracle_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    (
        movie_id,
        chinese_title,
        answer_text,
        release_date,
        director,
        cast,
        genre,
    ) = GENERAL_RELEVANCE_MOVIE_FIXTURES[case_id]
    valid_movie = {
        "movie_id": movie_id,
        "chinese_title": chinese_title,
        "release_date": release_date,
        "director": director,
        "cast": cast,
        "genre": genre,
    }
    valid_answer = {"answer_markdown": answer_text, "movies": [valid_movie]}

    module._assert_general_relevance_movie_case(case_id, valid_answer)

    with pytest.raises(module.SmokeFailure, match="movie case contract"):
        module._assert_general_relevance_movie_case(
            case_id,
            {"answer_markdown": "今天天氣很好", "movies": [valid_movie]},
        )

    wrong_movie = {
        **valid_movie,
        "chinese_title": "無關片名",
        "english_title": "Unrelated title",
        "release_date": "1800-01-01",
        "director": "錯誤導演",
        "cast": "錯誤演員",
        "genre": "科幻",
    }
    with pytest.raises(module.SmokeFailure, match="movie case contract"):
        module._assert_general_relevance_movie_case(
            case_id,
            {"answer_markdown": answer_text, "movies": [wrong_movie]},
        )


@pytest.mark.parametrize("release_date", ["1985", "1988-02-29"])
def test_live_smoke_accepts_real_year_only_or_calendar_release_dates(
    release_date: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("valid_date_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    module._assert_general_relevance_movie_case(
        "cal-movie-03",
        {
            "answer_markdown": "八十年代犯罪警匪代表",
            "movies": [{"release_date": release_date, "genre": "犯罪 / 動作"}],
        },
    )


@pytest.mark.parametrize(
    "release_date",
    ["1985-13-01", "1985-99-99", "1985-02-29", "1985-04-31"],
)
def test_live_smoke_rejects_impossible_calendar_release_dates(
    release_date: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("invalid_date_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    with pytest.raises(module.SmokeFailure, match="movie case contract"):
        module._assert_general_relevance_movie_case(
            "cal-movie-03",
            {
                "answer_markdown": "八十年代犯罪警匪代表",
                "movies": [{"release_date": release_date, "genre": "犯罪 / 動作"}],
            },
        )


def test_live_smoke_general_relevance_genre_requires_an_exact_split_token() -> None:
    module_spec = importlib.util.spec_from_file_location("exact_genre_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    with pytest.raises(module.SmokeFailure, match="movie case contract"):
        module._assert_general_relevance_movie_case(
            "cal-movie-07",
            {
                "answer_markdown": "武打功夫與喜劇",
                "movies": [{"release_date": "1994", "genre": "非喜劇 / 動作"}],
            },
        )


def _pdf_answer(
    *,
    citation_id: str,
    movie_id: str,
    movie_title: str,
    page_number: int,
    source_filename: str,
) -> dict[str, object]:
    return {
        "answer_markdown": f"受控深度答案。[{citation_id}]",
        "citations": [
            {
                "citation_id": citation_id,
                "movie_id": movie_id,
                "movie_title": movie_title,
                "source_kind": "pdf_page",
                "page_number": page_number,
                "source_filename": source_filename,
                "excerpt": "受控摘錄",
            }
        ],
        "movies": [{"movie_id": movie_id, "chinese_title": movie_title}],
    }


@pytest.mark.parametrize(
    ("citation_id", "movie_id", "movie_title", "page_number", "source_filename"),
    [
        (
            "pdf:drunken-master-deep-analysis-v1:p1",
            "1978_ZQ_001",
            "醉拳",
            1,
            "S 級港⽚-醉拳.pdf",
        ),
        (
            "pdf:aces-go-places-deep-analysis-v1:p2",
            "1982_ZJPD_001",
            "最佳拍檔",
            2,
            "S 級港⽚-最佳拍檔.pdf",
        ),
    ],
)
def test_live_smoke_accepts_only_known_exact_pdf_bindings(
    citation_id: str,
    movie_id: str,
    movie_title: str,
    page_number: int,
    source_filename: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("valid_pdf_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    module._assert_ordered_citation_card_equality(
        _pdf_answer(
            citation_id=citation_id,
            movie_id=movie_id,
            movie_title=movie_title,
            page_number=page_number,
            source_filename=source_filename,
        )
    )


@pytest.mark.parametrize(
    ("citation_id", "movie_id", "movie_title", "page_number", "source_filename"),
    [
        (
            "pdf:drunken-master-deep-analysis-v1:p1evil",
            "1978_ZQ_001",
            "醉拳",
            1,
            "S 級港⽚-醉拳.pdf",
        ),
        (
            "pdf:drunken-master-deep-analysis-v1:p2",
            "1978_ZQ_001",
            "醉拳",
            1,
            "S 級港⽚-醉拳.pdf",
        ),
        (
            "pdf:drunken-master-deep-analysis-v1:p4",
            "1978_ZQ_001",
            "醉拳",
            4,
            "S 級港⽚-醉拳.pdf",
        ),
        (
            "pdf:drunken-master-deep-analysis-v1:p1",
            "1982_ZJPD_001",
            "最佳拍檔",
            1,
            "S 級港⽚-醉拳.pdf",
        ),
        (
            "pdf:drunken-master-deep-analysis-v1:p1",
            "1978_ZQ_001",
            "醉拳",
            1,
            "analysis.pdf",
        ),
        (
            "pdf:unknown-deep-analysis-v1:p1",
            "1978_ZQ_001",
            "醉拳",
            1,
            "S 級港⽚-醉拳.pdf",
        ),
    ],
)
def test_live_smoke_rejects_pdf_binding_drift(
    citation_id: str,
    movie_id: str,
    movie_title: str,
    page_number: int,
    source_filename: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("invalid_pdf_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    with pytest.raises(module.SmokeFailure, match="grounded answer contract"):
        module._assert_ordered_citation_card_equality(
            _pdf_answer(
                citation_id=citation_id,
                movie_id=movie_id,
                movie_title=movie_title,
                page_number=page_number,
                source_filename=source_filename,
            )
        )


def _metadata_answer(movie_id: str) -> dict[str, object]:
    citation_id = f"metadata:{movie_id}"
    return {
        "answer_markdown": f"受控答案。[{citation_id}]",
        "citations": [
            {
                "citation_id": citation_id,
                "movie_id": movie_id,
                "movie_title": "受控電影",
                "source_kind": "movie_metadata",
                "page_number": None,
                "source_filename": None,
                "excerpt": "受控摘錄",
            }
        ],
        "movies": [{"movie_id": movie_id, "chinese_title": "受控電影"}],
    }


@pytest.mark.parametrize("movie_id", ["A", "A" + "_" * 127])
def test_live_smoke_accepts_backend_authorized_movie_id_boundaries(
    movie_id: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("valid_movie_id_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    module._assert_ordered_citation_card_equality(_metadata_answer(movie_id))


@pytest.mark.parametrize(
    "movie_id",
    ["", "_A", "-A", "A/B", "A.B", "A%2FB", "A B", "A\nB", "電影A", "A" * 129],
)
def test_live_smoke_rejects_movie_ids_outside_backend_authority(
    movie_id: str,
) -> None:
    module_spec = importlib.util.spec_from_file_location("invalid_movie_id_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    with pytest.raises(module.SmokeFailure, match="grounded answer contract"):
        module._assert_ordered_citation_card_equality(_metadata_answer(movie_id))


def test_live_smoke_recommendation_cards_reject_invalid_movie_ids() -> None:
    module_spec = importlib.util.spec_from_file_location("card_movie_id_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    answer = _metadata_answer("../A")
    movie = answer["movies"][0]
    assert isinstance(movie, dict)
    movie.update({"genre": "喜劇", "tier": "A", "poster_url": None})
    with pytest.raises(module.SmokeFailure, match="recommendation movie card"):
        module._movie_cards(answer)


def test_live_smoke_validates_movie_id_before_building_poster_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module_spec = importlib.util.spec_from_file_location("poster_movie_id_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    monkeypatch.setattr(
        module,
        "_parallel_mobile_poster_requests",
        lambda *_args, **_kwargs: [module.HttpResult(404, {}, b"")],
    )
    with pytest.raises(module.SmokeFailure, match="returned movie card is invalid"):
        module._assert_returned_posters(
            "http://localhost",
            {"movies": [{"movie_id": "../A", "poster_url": None}]},
            5,
            "rag_demo_session=fixture",
        )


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
    assert all(
        cookie == cookie_header for cookie, _user_agent in _SmokeHandler.poster_request_headers
    )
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
        "answer_markdown": "第二部。[metadata:B]\n第一部。[metadata:A]",
        "citations": [
            {
                "citation_id": "metadata:B",
                "movie_id": "B",
                "movie_title": "第二部",
                "source_kind": "movie_metadata",
                "page_number": None,
                "source_filename": None,
                "excerpt": "第二部摘錄",
            },
            {
                "citation_id": "metadata:A",
                "movie_id": "A",
                "movie_title": "第一部",
                "source_kind": "movie_metadata",
                "page_number": None,
                "source_filename": None,
                "excerpt": "第一部摘錄",
            },
        ],
        "movies": [
            {"movie_id": "A", "chinese_title": "第一部", "poster_url": None},
            {"movie_id": "B", "chinese_title": "第二部", "poster_url": None},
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
        "answer_markdown": (
            "兩頁證據支持同一部電影。"
            "[pdf:drunken-master-deep-analysis-v1:p1]"
            "[pdf:drunken-master-deep-analysis-v1:p2]"
        ),
        "citations": [
            {
                "citation_id": "pdf:drunken-master-deep-analysis-v1:p1",
                "movie_id": "1978_ZQ_001",
                "movie_title": "醉拳",
                "source_kind": "pdf_page",
                "page_number": 1,
                "source_filename": "S 級港⽚-醉拳.pdf",
                "excerpt": "第一頁摘錄",
            },
            {
                "citation_id": "pdf:drunken-master-deep-analysis-v1:p2",
                "movie_id": "1978_ZQ_001",
                "movie_title": "醉拳",
                "source_kind": "pdf_page",
                "page_number": 2,
                "source_filename": "S 級港⽚-醉拳.pdf",
                "excerpt": "第二頁摘錄",
            },
        ],
        "movies": [
            {
                "movie_id": "1978_ZQ_001",
                "chinese_title": "醉拳",
                "poster_url": None,
            }
        ],
    }

    def request(
        _opener: object,
        _base_url: str,
        _method: str,
        path: str,
        **_kwargs: object,
    ) -> object:
        if path == "/api/posters/1978_ZQ_001":
            return module.HttpResult(404, {"content-type": "application/json"}, b"{}")
        return module.HttpResult(
            200,
            {"content-type": "application/json"},
            json.dumps(payload).encode("utf-8"),
        )

    monkeypatch.setattr(
        module,
        "_request",
        request,
    )

    assert (
        module._chat(
            urllib.request.build_opener(),
            "http://localhost",
            "question",
            5,
            session_cookie="rag_demo_session=fixture",
        )
        == payload
    )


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
            monkeypatch.setenv(
                "RAG_EXPECTED_PRIVATE_BUCKET",
                "fixture-project-123-hk-movie-rag-release",
            )
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    str(SMOKE),
                    "--base-url",
                    base_url,
                    "--expected-revision",
                    _SmokeHandler.serving_revision,
                    "--expected-image-digest",
                    _SmokeHandler.image_digest,
                ],
            )
            exit_code = module.main()
    finally:
        _SmokeHandler.extra_recommendation = None

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert report["passed"] is False
    assert "contract failed" in report["error"]


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("person_credit_mismatch", "person-qualified recommendation contract failed"),
        ("person_followup_overlap", "person history follow-up contract failed"),
        ("person_genre_mismatch", "person and genre recommendation contract failed"),
        ("comedy_non_exact_genre", "comedy recommendation contract failed"),
        ("followup_non_exact_genre", "history follow-up contract failed"),
        ("person_non_exact_genre", "person and genre recommendation contract failed"),
        ("metadata_answer_missing_year", "known metadata answer contract failed"),
        ("metadata_answer_missing_director", "known metadata answer contract failed"),
        ("metadata_wrong_release_date", "known metadata answer contract failed"),
        ("metadata_wrong_director", "known metadata answer contract failed"),
        ("drunken_topic_drift", "deep answer topic contract failed"),
        ("aces_topic_drift", "deep answer topic contract failed"),
        ("drunken_question_echo", "deep answer topic contract failed"),
        ("aces_question_echo", "deep answer topic contract failed"),
        ("ood_evidence_leak", "general relevance OOD contract failed"),
        ("irrelevant_answer", "structured recommendation answer contract failed"),
        ("wrong_citation", "grounded answer contract failed"),
        ("null_poster_serves", "null poster endpoint was not absent"),
        ("wrong_rights_status", "returned poster proxy contract failed"),
    ],
)
def test_live_smoke_fails_closed_on_person_or_ood_contract_drift(
    scenario: str,
    expected_error: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if the live gate observes but does not enforce the new retrieval boundaries."""
    module_spec = importlib.util.spec_from_file_location(f"{scenario}_live_smoke", SMOKE)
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
    setattr(_SmokeHandler, scenario, True)
    try:
        with _smoke_server() as base_url:
            monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
            monkeypatch.setenv(
                "RAG_EXPECTED_PRIVATE_BUCKET",
                "fixture-project-123-hk-movie-rag-release",
            )
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    str(SMOKE),
                    "--base-url",
                    base_url,
                    "--expected-revision",
                    _SmokeHandler.serving_revision,
                    "--expected-image-digest",
                    _SmokeHandler.image_digest,
                ],
            )
            exit_code = module.main()
    finally:
        setattr(_SmokeHandler, scenario, False)

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 1
    assert report["passed"] is False
    assert report["error"] == expected_error
    assert _SmokeHandler.access_code not in captured.out + captured.err
    assert _SmokeHandler.session_token not in captured.out + captured.err


def test_live_smoke_probes_every_tamper_shape_against_every_protected_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module_spec = importlib.util.spec_from_file_location("tamper_matrix_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    calls: list[tuple[str, str, str]] = []

    def request(
        _opener: object,
        _base_url: str,
        method: str,
        path: str,
        **kwargs: object,
    ) -> object:
        headers = kwargs.get("headers")
        assert isinstance(headers, dict)
        cookie = headers.get("Cookie")
        assert isinstance(cookie, str)
        calls.append((method, path, cookie))
        return module.HttpResult(401, {}, b"")

    monkeypatch.setattr(module, "_request", request)
    module._assert_tampered_session_rejected(
        urllib.request.build_opener(),
        "http://localhost",
        "rag_demo_session=opaque-session-token",
        5,
    )

    assert calls == [
        (method, path, cookie)
        for cookie in TAMPERED_SESSION_COOKIES
        for method, path in TAMPERED_PROTECTED_ENDPOINTS
    ]


@pytest.mark.parametrize(
    ("target_method", "target_path", "target_cookie"),
    [
        (method, path, cookie)
        for cookie in TAMPERED_SESSION_COOKIES
        for method, path in TAMPERED_PROTECTED_ENDPOINTS
    ],
)
def test_live_smoke_rejects_if_any_tamper_shape_is_accepted_by_any_endpoint(
    target_method: str,
    target_path: str,
    target_cookie: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module_spec = importlib.util.spec_from_file_location("tamper_target_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)

    def request(
        _opener: object,
        _base_url: str,
        method: str,
        path: str,
        **kwargs: object,
    ) -> object:
        headers = kwargs.get("headers")
        assert isinstance(headers, dict)
        status = (
            200
            if (
                method == target_method
                and path == target_path
                and headers.get("Cookie") == target_cookie
            )
            else 401
        )
        return module.HttpResult(status, {}, b"")

    monkeypatch.setattr(module, "_request", request)
    with pytest.raises(module.SmokeFailure, match="tampered session cookie"):
        module._assert_tampered_session_rejected(
            urllib.request.build_opener(),
            "http://localhost",
            "rag_demo_session=opaque-session-token",
            5,
        )


@pytest.mark.parametrize(
    ("cookie_kwargs", "case_id"),
    [
        ({"domain_specified": True}, "domain-specified"),
        ({"domain_initial_dot": True}, "domain-initial-dot"),
        ({"secure": False}, "not-secure"),
        ({"path": "/api"}, "wrong-path"),
    ],
)
def test_live_smoke_login_requires_host_only_secure_root_cookiejar_state(
    cookie_kwargs: dict[str, object],
    case_id: str,
) -> None:
    del case_id
    module_spec = importlib.util.spec_from_file_location("cookiejar_state_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    raw_cookie = (
        f"rag_demo_session={_SmokeHandler.session_token}; Max-Age=3600; "
        "Path=/; Secure; HttpOnly; SameSite=Strict"
    )
    result = module.HttpResult(204, {"set-cookie": raw_cookie}, b"", (raw_cookie,))
    with pytest.raises(module.SmokeFailure, match="cookie attributes"):
        module._validated_session_cookie(
            result,
            _session_cookie_jar(**cookie_kwargs),
            _SmokeHandler.access_code,
        )


def test_live_smoke_login_rejects_domain_attribute_even_with_host_only_cookiejar() -> None:
    module_spec = importlib.util.spec_from_file_location("domain_header_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    raw_cookie = (
        f"rag_demo_session={_SmokeHandler.session_token}; Max-Age=3600; "
        "Domain=127.0.0.1; Path=/; Secure; HttpOnly; SameSite=Strict"
    )
    result = module.HttpResult(204, {"set-cookie": raw_cookie}, b"", (raw_cookie,))
    with pytest.raises(module.SmokeFailure, match="cookie attributes"):
        module._validated_session_cookie(
            result,
            _session_cookie_jar(),
            _SmokeHandler.access_code,
        )


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("accept_any_access_code", "incorrect access code was accepted"),
        ("wrong_code_sets_session_cookie", "incorrect access code was accepted"),
        ("accept_any_session_cookie", "tampered session cookie was not rejected"),
        ("accept_tampered_config_cookie", "tampered session cookie was not rejected"),
        ("accept_tampered_chat_cookie", "tampered session cookie was not rejected"),
        ("accept_tampered_poster_cookie", "tampered session cookie was not rejected"),
        ("accept_session_token_suffix", "tampered session cookie was not rejected"),
        ("session_cookie_missing_attributes", "demo session cookie attributes are invalid"),
        ("session_cookie_domain_attribute", "demo session cookie attributes are invalid"),
        ("logout_cookie_missing_attributes", "logout session cookie is invalid"),
        ("logout_cookie_domain_attribute", "logout session cookie is invalid"),
        ("redirect_health", "public health check failed"),
        ("redirect_config", "authenticated config request failed"),
    ],
)
def test_live_smoke_fails_closed_on_auth_or_redirect_drift(
    scenario: str,
    expected_error: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if a weak session boundary can hide behind otherwise valid responses."""
    module_spec = importlib.util.spec_from_file_location(f"{scenario}_auth_smoke", SMOKE)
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
    setattr(_SmokeHandler, scenario, True)
    try:
        with _smoke_server() as base_url:
            monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
            monkeypatch.setenv(
                "RAG_EXPECTED_PRIVATE_BUCKET",
                "fixture-project-123-hk-movie-rag-release",
            )
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    str(SMOKE),
                    "--base-url",
                    base_url,
                    "--expected-revision",
                    _SmokeHandler.serving_revision,
                    "--expected-image-digest",
                    _SmokeHandler.image_digest,
                ],
            )
            exit_code = module.main()
    finally:
        setattr(_SmokeHandler, scenario, False)

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 1
    assert report["passed"] is False
    assert report["error"] == expected_error
    assert _SmokeHandler.access_code not in captured.out + captured.err
    assert _SmokeHandler.session_token not in captured.out + captured.err


def test_live_smoke_rejects_extra_config_key_without_leaking_its_value(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if an unexpected infrastructure field can pass or reach the report."""
    module_spec = importlib.util.spec_from_file_location("extra_config_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    _SmokeHandler.config_extra_secret = True
    try:
        with _smoke_server() as base_url:
            monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
            monkeypatch.setenv(
                "RAG_EXPECTED_PRIVATE_BUCKET",
                "fixture-project-123-hk-movie-rag-release",
            )
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    str(SMOKE),
                    "--base-url",
                    base_url,
                    "--expected-revision",
                    _SmokeHandler.serving_revision,
                    "--expected-image-digest",
                    _SmokeHandler.image_digest,
                ],
            )
            exit_code = module.main()
    finally:
        _SmokeHandler.config_extra_secret = False

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 1
    assert report["error"] == "graph response crossed the public trust boundary"
    assert "fixture-secret-must-not-leak" not in captured.out + captured.err
    assert "database_password" not in captured.out + captured.err


def test_live_smoke_uses_separate_exact_legacy_disabled_and_enabled_config_modes() -> None:
    module_spec = importlib.util.spec_from_file_location("graph_mode_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    base = {
        "access_mode": "restricted_demo",
        "rag_release_id": "v1.2-demo",
        "status": "active",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimension": 768,
        "generation_model": "gemini-3.5-flash-lite",
        "relevance_policy_sha256": (
            "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
        ),
        "poster_authority_sha256": (
            "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
        ),
        "serving_revision": _SmokeHandler.serving_revision,
        "image_digest": _SmokeHandler.image_digest,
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

    def result(payload: dict[str, Any]) -> Any:
        return module.HttpResult(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(payload).encode(),
        )

    module._assert_config(
        result(base),
        expected_revision=_SmokeHandler.serving_revision,
        expected_image_digest=_SmokeHandler.image_digest,
        expected_graph_mode="legacy",
        expected_graph_projection_sha256=None,
        expected_graph_asset_sha256=None,
    )
    disabled = {**base, "graph_enabled": False}
    module._assert_config(
        result(disabled),
        expected_revision=_SmokeHandler.serving_revision,
        expected_image_digest=_SmokeHandler.image_digest,
        expected_graph_mode="disabled",
        expected_graph_projection_sha256=None,
        expected_graph_asset_sha256=None,
    )
    enabled = {
        **base,
        "graph_enabled": True,
        "graph_projection_id": "v1.2-kg1",
        "graph_projection_sha256": "3" * 64,
        "graph_asset_sha256": "6" * 64,
    }
    module._assert_config(
        result(enabled),
        expected_revision=_SmokeHandler.serving_revision,
        expected_image_digest=_SmokeHandler.image_digest,
        expected_graph_mode="enabled",
        expected_graph_projection_sha256="3" * 64,
        expected_graph_asset_sha256="6" * 64,
    )
    for payload, mode in ((base, "disabled"), (disabled, "legacy"), (enabled, "disabled")):
        with pytest.raises(module.SmokeFailure):
            module._assert_config(
                result(payload),
                expected_revision=_SmokeHandler.serving_revision,
                expected_image_digest=_SmokeHandler.image_digest,
                expected_graph_mode=mode,
                expected_graph_projection_sha256=None,
                expected_graph_asset_sha256=None,
            )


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
        monkeypatch.setenv(
            "RAG_EXPECTED_PRIVATE_BUCKET",
            "fixture-project-123-hk-movie-rag-release",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                str(SMOKE),
                "--base-url",
                base_url,
                "--expected-revision",
                _SmokeHandler.serving_revision,
                "--expected-image-digest",
                _SmokeHandler.image_digest,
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
        "general_relevance_movie_cases": 20,
        "general_relevance_ood_cases": 20,
        "incorrect_access_code_rejected": True,
        "login": True,
        "logout": True,
        "metadata_answer": True,
        "known_unavailable_poster": True,
        "known_unavailable_poster_card": True,
        "poster_aces_go_places": True,
        "poster_drunken_master": True,
        "person_and_genre_exact_three": True,
        "person_followup_excludes_prior": True,
        "person_simplified_exact_three": True,
        "person_simplified_default_five": True,
        "person_traditional_exact_three": True,
        "person_traditional_default_five": True,
        "returned_posters": True,
        "out_of_domain_rejected": True,
        "post_logout_chat_rejected": True,
        "post_logout_config_rejected": True,
        "public_health": True,
        "s_tier_only_excludes_b_tier": True,
        "tampered_session_cookie_rejected": True,
        "unauthenticated_chat_rejected": True,
        "unauthenticated_poster_rejected": True,
    }
    assert _SmokeHandler.requested_posters.count("1978_ZQ_001") == 8
    assert _SmokeHandler.requested_posters.count("1982_ZJPD_001") == 7
    assert _SmokeHandler.requested_posters.count(_SmokeHandler.unavailable_movie_id) == 1
    questions = [str(request.get("question", "")) for request in _SmokeHandler.chat_requests]
    assert "推荐3部周星驰主演的电影。" in questions
    assert "推薦3部周星馳主演的電影。" in questions
    assert "推荐周星驰的好电影" in questions
    assert "推薦周星馳的好電影" in questions
    assert "再推薦3部，不要重複。" in questions
    assert "推薦3部周星馳主演的喜劇電影。" in questions
    assert "最近哪隻股票值得買？" in questions
    assert sum(question in GENERAL_RELEVANCE_MOVIE_QUESTIONS for question in questions) == 20
    assert sum(question in GENERAL_RELEVANCE_OOD_QUESTIONS for question in questions) == 20


def test_live_smoke_enabled_mode_exercises_the_governed_graph_product_contract(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_spec = importlib.util.spec_from_file_location("enabled_graph_live_smoke", SMOKE)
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
    _SmokeHandler.graph_enabled = True
    try:
        with _smoke_server() as base_url:
            monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
            monkeypatch.setenv(
                "RAG_EXPECTED_PRIVATE_BUCKET",
                "fixture-project-123-hk-movie-rag-release",
            )
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    str(SMOKE),
                    "--base-url",
                    base_url,
                    "--expected-revision",
                    _SmokeHandler.serving_revision,
                    "--expected-image-digest",
                    _SmokeHandler.image_digest,
                    "--expected-graph-mode",
                    "enabled",
                    "--expected-graph-projection-sha256",
                    "3" * 64,
                    "--expected-graph-asset-sha256",
                    "6" * 64,
                ],
            )
            exit_code = module.main()
    finally:
        _SmokeHandler.graph_enabled = False

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 0, report
    assert report["passed"] is True
    assert report["checks"]["graph_exact_movie"] is True
    assert report["checks"]["graph_person_name_only"] is True
    assert report["checks"]["graph_three_hop_and_fourth_rejected"] is True
    assert report["checks"]["graph_paths"] is True
    assert report["checks"]["graph_recommendations_deterministic"] is True
    assert report["checks"]["graph_simplified_collision"] is True
    assert report["checks"]["graph_explanation_ordered"] is True
    assert report["checks"]["graph_available_poster"] is True
    assert report["checks"]["graph_unavailable_poster"] is True
    assert report["checks"]["graph_auth_first"] is True


def _load_live_smoke_module(name: str) -> Any:
    module_spec = importlib.util.spec_from_file_location(name, SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    return module


def _public_alias(
    label: str,
    source_fields: list[str],
    movie_ids: list[str],
) -> dict[str, Any]:
    return {
        "source_label": label,
        "source_fields": source_fields,
        "occurrence_count": len(movie_ids),
        "source_movie_ids": movie_ids,
        "evidence_set_sha256": "f" * 64,
    }


def _canonical_movie_payload_sha256(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def test_live_smoke_graph_alias_scopes_and_movie_payload_digest_are_exact() -> None:
    module = _load_live_smoke_module("graph_alias_scope_live_smoke")
    digest = "3" * 64
    movie = _SmokeHandler._graph_entity("movie:1978_ZQ_001", "醉拳")
    movie["aliases"] = [_public_alias("醉拳", ["chinese_title"], ["1978_ZQ_001"])]
    movie["movie_payload_sha256"] = _canonical_movie_payload_sha256(movie["movie_payload"])
    person = _SmokeHandler._graph_entity(_SmokeHandler.graph_person_id, "袁和平")
    person["aliases"] = [_public_alias("袁和平", ["director"], ["1978_ZQ_001"])]
    genre = _SmokeHandler._graph_entity("genre:%E5%8B%95%E4%BD%9C", "動作")
    genre["aliases"] = [_public_alias("動作", ["genre"], ["1978_ZQ_001"])]

    module._assert_public_graph_entity(movie, digest)
    module._assert_public_graph_entity(person, digest)
    module._assert_public_graph_entity(genre, digest)

    for entity, invalid_field in (
        (movie, "director"),
        (person, "chinese_title"),
        (genre, "cast"),
    ):
        mutated = json.loads(json.dumps(entity))
        mutated["aliases"][0]["source_fields"] = [invalid_field]
        with pytest.raises(module.SmokeFailure):
            module._assert_public_graph_entity(mutated, digest)

    wrong_digest = json.loads(json.dumps(movie))
    wrong_digest["movie_payload_sha256"] = "0" * 64
    with pytest.raises(module.SmokeFailure):
        module._assert_public_graph_entity(wrong_digest, digest)


@pytest.mark.parametrize(
    ("predicate", "subject", "object_"),
    [
        ("ACTED_IN", _SmokeHandler.graph_person_id, "movie:1978_ZQ_001"),
        ("DIRECTED_BY", "movie:1978_ZQ_001", _SmokeHandler.graph_person_id),
        ("WRITTEN_BY", "movie:1978_ZQ_001", _SmokeHandler.graph_person_id),
        ("HAS_GENRE", "movie:1978_ZQ_001", "genre:%E5%8B%95%E4%BD%9C"),
    ],
)
def test_live_smoke_graph_edge_predicates_enforce_direction_and_entity_kinds(
    predicate: str,
    subject: str,
    object_: str,
) -> None:
    module = _load_live_smoke_module(f"graph_edge_{predicate.lower()}_live_smoke")
    edge = _SmokeHandler._graph_edge("a" * 64, predicate, subject, object_)
    module._assert_public_graph_edge(edge, "3" * 64)

    reversed_edge = _SmokeHandler._graph_edge("b" * 64, predicate, object_, subject)
    with pytest.raises(module.SmokeFailure):
        module._assert_public_graph_edge(reversed_edge, "3" * 64)


def test_live_smoke_graph_json_helpers_convert_non_objects_to_smoke_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_live_smoke_module("graph_mapping_guard_live_smoke")

    class NonObjectResult:
        status = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}
        body = b"[]"

        @staticmethod
        def json() -> list[object]:
            return []

    result = NonObjectResult()
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: result)
    with pytest.raises(module.SmokeFailure):
        module._graph_json(
            object(),
            "https://demo.example",
            "GET",
            "/api/graph/search",
            1.0,
            "rag_demo_session=session-canary",
            "3" * 64,
        )
    with pytest.raises(module.SmokeFailure):
        module._chat(
            object(),
            "https://demo.example",
            "question",
            1.0,
            session_cookie="rag_demo_session=session-canary",
        )
    with pytest.raises(module.SmokeFailure):
        module._assert_graph_error(result, 200, "ignored", binding=False)


def test_live_smoke_trust_scanner_uses_high_confidence_markers_and_dynamic_canaries() -> None:
    module = _load_live_smoke_module("graph_trust_scanner_live_smoke")
    access_code = "dynamic-access-code-canary"
    session_token = "dynamic-session-token-canary"
    private_bucket = "fixture-project-123-hk-movie-rag-release"
    safe = {
        "answer_markdown": (
            "An authorization update can mention a bearer role, a password scene, "
            "or https://example.com without exposing a credential."
        ),
        "poster_url": "/api/posters/1978_ZQ_001",
    }
    module._assert_trust_safe(
        safe,
        dynamic_canaries=(access_code, session_token, private_bucket),
    )

    unsafe_values = (
        {"database_password": "redacted-looking-but-forbidden"},
        {"answer": "gs://private-release/object"},
        {"answer": "Traceback (most recent call last): provider detail"},
        {"answer": "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature"},
        {"answer": access_code},
        {"answer": session_token},
        {"answer": private_bucket},
    )
    for value in unsafe_values:
        with pytest.raises(module.SmokeFailure):
            module._assert_trust_safe(
                value,
                dynamic_canaries=(access_code, session_token, private_bucket),
            )

    result = module.HttpResult(
        200,
        {"content-type": "application/json", "x-probe": private_bucket},
        b'{"status":"ok"}',
    )
    with pytest.raises(module.SmokeFailure):
        module._assert_response_trust_safe(
            result,
            dynamic_canaries=(access_code, session_token, private_bucket),
            allow_set_cookie=False,
        )


def test_live_smoke_auth_gate_probes_all_six_graph_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_live_smoke_module("graph_auth_six_routes_live_smoke")
    observed: list[tuple[str, str]] = []

    def reject(
        opener: object,
        base_url: str,
        method: str,
        path: str,
        **kwargs: object,
    ) -> Any:
        del opener, base_url, kwargs
        observed.append((method, path))
        return module.HttpResult(
            401,
            {"content-type": "application/json"},
            json.dumps({"detail": "authentication required", "request_id": "9" * 32}).encode(),
        )

    monkeypatch.setattr(module, "_request", reject)
    module._assert_all_graph_routes_require_auth(
        object(),
        "https://demo.example",
        1.0,
    )

    assert observed == [
        ("GET", "/api/graph/search?q=%E9%86%89%E6%8B%B3&entity_type=movie&limit=20"),
        ("GET", "/api/graph/entities/movie%3A1978_ZQ_001"),
        ("POST", "/api/graph/neighborhood"),
        ("POST", "/api/graph/paths"),
        ("POST", "/api/graph/recommendations"),
        ("POST", "/api/graph/explain"),
    ]


@pytest.mark.parametrize("path", ["/header-success", "/header-error"])
def test_live_smoke_request_scans_raw_success_and_error_responses_for_dynamic_canaries(
    path: str,
) -> None:
    module = _load_live_smoke_module(f"raw_trust_{path.removeprefix('/').replace('-', '_')}")
    module._ACTIVE_TRUST_CANARIES = ("MiXeD Value, 123",)

    with _smoke_server() as base_url, pytest.raises(module.SmokeFailure):
        module._request(
            urllib.request.build_opener(),
            base_url,
            "GET",
            path,
            timeout=5,
        )


def test_live_smoke_rejects_dynamic_canary_in_extra_set_cookie_header() -> None:
    module = _load_live_smoke_module("extra_set_cookie_trust_live_smoke")
    canary = "dynamic-extra-cookie-canary"
    module._ACTIVE_TRUST_CANARIES = (canary,)
    _SmokeHandler.session_extra_cookie_value = canary
    try:
        with _smoke_server() as base_url, pytest.raises(module.SmokeFailure):
            module._request(
                urllib.request.build_opener(),
                base_url,
                "POST",
                "/api/session",
                payload={"access_code": _SmokeHandler.access_code},
                timeout=5,
            )
    finally:
        _SmokeHandler.session_extra_cookie_value = None


def test_live_smoke_rejects_canary_in_first_duplicate_response_header() -> None:
    module = _load_live_smoke_module("duplicate_header_trust_live_smoke")
    canary = "dynamic-first-header-canary"
    module._ACTIVE_TRUST_CANARIES = (canary,)
    _SmokeHandler.duplicate_header_values = (canary, "ordinary-second-value")
    try:
        with _smoke_server() as base_url, pytest.raises(module.SmokeFailure):
            module._request(
                urllib.request.build_opener(),
                base_url,
                "GET",
                "/duplicate-header",
                timeout=5,
            )
    finally:
        _SmokeHandler.duplicate_header_values = None


def test_live_smoke_rejects_forbidden_extra_key_in_decoded_chat_json() -> None:
    module = _load_live_smoke_module("decoded_chat_trust_live_smoke")
    _SmokeHandler.chat_extra_forbidden_key = True
    try:
        with _smoke_server() as base_url:
            result = module._request(
                urllib.request.build_opener(),
                base_url,
                "POST",
                "/api/chat",
                payload={"question": "醉拳是哪一年上映？"},
                headers={"Cookie": f"rag_demo_session={_SmokeHandler.session_token}"},
                timeout=5,
            )
            with pytest.raises(module.SmokeFailure):
                result.json()
    finally:
        _SmokeHandler.chat_extra_forbidden_key = False


def test_live_smoke_accepts_valid_session_cookie_and_ordinary_cookie_and_text() -> None:
    module = _load_live_smoke_module("ordinary_cookie_trust_live_smoke")
    module._ACTIVE_TRUST_CANARIES = (
        _SmokeHandler.access_code,
        _SmokeHandler.private_bucket,
    )
    _SmokeHandler.session_extra_cookie_value = "ordinary-preference"
    _SmokeHandler.duplicate_header_values = (
        "ordinary authorization word",
        "https://example.com/ordinary",
    )
    try:
        with _smoke_server() as base_url:
            cookies = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
            login = module._request(
                opener,
                base_url,
                "POST",
                "/api/session",
                payload={"access_code": _SmokeHandler.access_code},
                timeout=5,
            )
            session_cookie = module._validated_session_cookie(
                login,
                cookies,
                _SmokeHandler.access_code,
            )
            session_token = session_cookie.partition("=")[2]
            module._ACTIVE_TRUST_CANARIES = (*module._ACTIVE_TRUST_CANARIES, session_token)
            module._assert_validated_session_response_trust_safe(login, session_token)
            result = module._request(
                opener,
                base_url,
                "GET",
                "/duplicate-header",
                timeout=5,
            )
            assert result.body == b"ordinary response text"
    finally:
        _SmokeHandler.session_extra_cookie_value = None
        _SmokeHandler.duplicate_header_values = None


def test_live_smoke_recommendation_contract_enforces_caps_formula_order_and_bindings() -> None:
    module = _load_live_smoke_module("graph_recommendation_contract_live_smoke")
    digest = "3" * 64
    anchor = "movie:1978_ZQ_001"

    def item(movie_id: str, edge_digit: str) -> dict[str, Any]:
        return {
            "entity": _SmokeHandler._graph_entity(movie_id, movie_id),
            "graph_score": 5,
            "reasons": [
                {
                    "component": "shared_director",
                    "contributors": [
                        {
                            "entity": _SmokeHandler._graph_entity(
                                _SmokeHandler.graph_person_id,
                                "袁和平",
                            ),
                            "anchor_edge_id": edge_digit * 64,
                            "candidate_edge_id": chr(ord(edge_digit) + 1) * 64,
                        }
                    ],
                    "additional_shared_count": 0,
                }
            ],
            "semantic_distance": None,
        }

    response = {
        **_SmokeHandler._graph_binding(),
        "anchor_entity_id": anchor,
        "items": [
            item("movie:1982_ZJPD_001", "a"),
            item("movie:1983_ABC_001", "c"),
        ],
    }
    module._assert_graph_recommendation_contract(
        response,
        expected_digest=digest,
        anchor_entity_id=anchor,
        limit=8,
    )

    wrong_order = json.loads(json.dumps(response))
    wrong_order["items"].reverse()
    wrong_score = json.loads(json.dumps(response))
    wrong_score["items"][0]["graph_score"] = 4
    duplicate_binding = json.loads(json.dumps(response))
    duplicate_binding["items"][0]["reasons"].append(
        {
            "component": "shared_screenwriter",
            "contributors": [
                {
                    "entity": _SmokeHandler._graph_entity(
                        "person-name:" + "7" * 64,
                        "測試編劇",
                    ),
                    "anchor_edge_id": "a" * 64,
                    "candidate_edge_id": "b" * 64,
                }
            ],
            "additional_shared_count": 0,
        }
    )
    over_limit = json.loads(json.dumps(response))
    over_limit["items"] = [
        item(f"movie:200{index}_FIXTURE_{index:03d}", hex(index + 1)[2:]) for index in range(9)
    ]

    for invalid in (wrong_order, wrong_score, duplicate_binding, over_limit):
        with pytest.raises(module.SmokeFailure):
            module._assert_graph_recommendation_contract(
                invalid,
                expected_digest=digest,
                anchor_entity_id=anchor,
                limit=8,
            )


def test_live_smoke_neighborhood_rejects_duplicate_edge_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_live_smoke_module("graph_neighborhood_duplicate_edge_live_smoke")
    digest = "3" * 64
    origin = "movie:1978_ZQ_001"
    person = _SmokeHandler.graph_person_id
    edge = _SmokeHandler._graph_edge("a" * 64, "DIRECTED_BY", origin, person)
    response = {
        **_SmokeHandler._graph_binding(),
        "origin_entity_id": origin,
        "expanded_entity_id": origin,
        "groups": [
            {
                "entity": _SmokeHandler._graph_entity(person, "袁和平"),
                "edges": [edge, json.loads(json.dumps(edge))],
            }
        ],
        "next_cursor": None,
        "has_more": False,
    }
    monkeypatch.setattr(module, "_graph_json", lambda *args, **kwargs: response)

    with pytest.raises(module.SmokeFailure):
        module._graph_neighborhood_pages(
            object(),
            "https://demo.example",
            1.0,
            "rag_demo_session=session-canary",
            digest,
            origin=origin,
            expanded=origin,
            entity_ids=[origin],
            edge_ids=[],
        )


@pytest.mark.parametrize("reuse", ["prior_entity", "prior_edge"])
def test_live_smoke_neighborhood_rejects_ids_already_in_the_supplied_path(
    monkeypatch: pytest.MonkeyPatch, reuse: str
) -> None:
    module = _load_live_smoke_module(f"graph_neighborhood_{reuse}_live_smoke")
    digest = "3" * 64
    origin = "movie:1978_ZQ_001"
    person = _SmokeHandler.graph_person_id
    prior_edge = "a" * 64
    if reuse == "prior_entity":
        adjacent = origin
        returned_edge = _SmokeHandler._graph_edge("b" * 64, "DIRECTED_BY", origin, person)
    else:
        adjacent = "movie:1982_ZJPD_001"
        returned_edge = _SmokeHandler._graph_edge(prior_edge, "DIRECTED_BY", adjacent, person)
    response = {
        **_SmokeHandler._graph_binding(),
        "origin_entity_id": origin,
        "expanded_entity_id": person,
        "groups": [
            {
                "entity": _SmokeHandler._graph_entity(adjacent, "重用節點"),
                "edges": [returned_edge],
            }
        ],
        "next_cursor": None,
        "has_more": False,
    }
    monkeypatch.setattr(module, "_graph_json", lambda *args, **kwargs: response)

    with pytest.raises(module.SmokeFailure):
        module._graph_neighborhood_pages(
            object(),
            "https://demo.example",
            1.0,
            "rag_demo_session=session-canary",
            digest,
            origin=origin,
            expanded=person,
            entity_ids=[origin, person],
            edge_ids=[prior_edge],
        )


def test_live_smoke_paths_require_the_exact_discovered_two_edge_path() -> None:
    module = _load_live_smoke_module("graph_exact_discovered_path_live_smoke")
    digest = "3" * 64
    source = "movie:1978_ZQ_001"
    middle = _SmokeHandler.graph_person_id
    target = "movie:1982_ZJPD_001"
    edge1 = "a" * 64
    edge2 = "b" * 64

    def response(via: str, first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
        return {
            **_SmokeHandler._graph_binding(),
            "source_entity_id": source,
            "target_entity_id": target,
            "paths": [
                {
                    "entities": [
                        _SmokeHandler._graph_entity(source, "醉拳"),
                        _SmokeHandler._graph_entity(
                            via,
                            "袁和平" if via.startswith("person-name:") else "動作",
                        ),
                        _SmokeHandler._graph_entity(target, "最佳拍檔"),
                    ],
                    "edges": [first, second],
                }
            ],
            "incomplete": False,
        }

    discovered = response(
        middle,
        _SmokeHandler._graph_edge(edge1, "DIRECTED_BY", source, middle),
        _SmokeHandler._graph_edge(edge2, "DIRECTED_BY", target, middle),
    )
    module._assert_graph_paths_contract(
        discovered,
        expected_digest=digest,
        source_entity_id=source,
        target_entity_id=target,
        discovered_entity_ids=(source, middle, target),
        discovered_edge_ids=(edge1, edge2),
    )

    genre = "genre:%E5%8B%95%E4%BD%9C"
    alternate_only = response(
        genre,
        _SmokeHandler._graph_edge("c" * 64, "HAS_GENRE", source, genre),
        _SmokeHandler._graph_edge("d" * 64, "HAS_GENRE", target, genre),
    )
    with pytest.raises(module.SmokeFailure):
        module._assert_graph_paths_contract(
            alternate_only,
            expected_digest=digest,
            source_entity_id=source,
            target_entity_id=target,
            discovered_entity_ids=(source, middle, target),
            discovered_edge_ids=(edge1, edge2),
        )


def test_live_smoke_explanation_rejects_graph_citation_binding_drift() -> None:
    module = _load_live_smoke_module("graph_explanation_binding_live_smoke")
    digest = "3" * 64
    source = "movie:1978_ZQ_001"
    person = _SmokeHandler.graph_person_id
    target = "movie:1982_ZJPD_001"
    edge1 = "a" * 64
    edge2 = "b" * 64

    def citation(edge_id: str, movie: str, label: str) -> dict[str, Any]:
        return {
            "citation_id": f"graph:{edge_id}",
            "source_kind": "graph_edge",
            "edge_id": edge_id,
            "predicate": "DIRECTED_BY",
            "subject_entity_id": movie,
            "subject_label": label,
            "object_entity_id": person,
            "object_label": "袁和平",
            "source_movie_id": movie.removeprefix("movie:"),
            "source_field": "director",
            "source_value_sha256": "1" * 64,
        }

    citations = [citation(edge1, source, "醉拳"), citation(edge2, target, "最佳拍檔")]
    response = {
        **_SmokeHandler._graph_binding(),
        "answer_markdown": f"證據 [{citations[0]['citation_id']}] 再到 [{citations[1]['citation_id']}]",
        "citation_ids": [item["citation_id"] for item in citations],
        "citations": citations,
        "path_entity_ids": [source, person, target],
        "path_edge_ids": [edge1, edge2],
    }
    module._assert_graph_explanation_contract(
        response,
        expected_digest=digest,
        expected_entity_ids=(source, person, target),
        expected_edge_ids=(edge1, edge2),
    )

    wrong_binding = json.loads(json.dumps(response))
    wrong_binding["citations"][1]["source_movie_id"] = "1978_ZQ_001"
    with pytest.raises(module.SmokeFailure):
        module._assert_graph_explanation_contract(
            wrong_binding,
            expected_digest=digest,
            expected_entity_ids=(source, person, target),
            expected_edge_ids=(edge1, edge2),
        )

    self_consistent_relabel = json.loads(json.dumps(response))
    self_consistent_relabel["citations"][1].update(
        {
            "subject_entity_id": "movie:1983_ABC_001",
            "subject_label": "另一套電影",
            "source_movie_id": "1983_ABC_001",
        }
    )
    with pytest.raises(module.SmokeFailure):
        module._assert_graph_explanation_contract(
            self_consistent_relabel,
            expected_digest=digest,
            expected_entity_ids=(source, person, target),
            expected_edge_ids=(edge1, edge2),
        )
