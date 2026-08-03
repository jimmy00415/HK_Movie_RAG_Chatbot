from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "gcp" / "deploy-demo.ps1"


def _powershell() -> str:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is unavailable")
    return executable


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, timeout=30)


def _write_release_fixture(source: Path) -> tuple[Path, list[str]]:
    bundle_dir = source / "artifacts" / "rag-demo" / "deploy"
    bundle_dir.mkdir(parents=True)
    derived = source / "assets" / "posters" / "derived"
    derived.mkdir(parents=True)
    poster_records: list[dict[str, object]] = []
    movie_ids: list[str] = []
    for index in range(4_545):
        movie_id = f"T{index:05d}"
        body = b"RIFF" + index.to_bytes(4, "little") + b"WEBPfixture"
        path = derived / f"{movie_id}.webp"
        path.write_bytes(body)
        movie_ids.append(movie_id)
        poster_records.append(
            {
                "record_kind": "poster",
                "movie_id": movie_id,
                "is_primary": True,
                "quality_status": "machine_passed",
                "derived_object_uri": f"assets/posters/derived/{movie_id}.webp",
                "derived_mime_type": "image/webp",
                "derived_content_sha256": hashlib.sha256(body).hexdigest(),
                "derived_byte_length": len(body),
            }
        )
    for index in range(113):
        poster_records.append(
            {
                "record_kind": "poster",
                "movie_id": f"U{index:05d}",
                "is_primary": True,
                "quality_status": "unavailable",
            }
        )
    bundle = bundle_dir / "rag_bundle.jsonl"
    bundle.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in poster_records),
        encoding="utf-8",
    )
    manifest = bundle_dir / "rag_release_manifest.json"
    manifest.write_text('{"fixture":"immutable"}\n', encoding="utf-8")
    return bundle_dir, movie_ids


def _write_fake_tools(bin_dir: Path) -> None:
    fake_uv = bin_dir / "fake_uv.py"
    fake_uv.write_text(
        r"""
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_EVENT_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({"tool": "uv", "args": args}) + "\n")
if (
    os.environ["FAKE_DEPLOY_SCENARIO"] == "head-advance"
    and args[:3] == ["run", "hk-movie-rag", "build-rag-bundle"]
):
    marker = pathlib.Path.cwd() / "head-drift.txt"
    marker.write_text(marker.read_text(encoding="utf-8") + "x" if marker.exists() else "x")
    subprocess.run(["git", "add", "head-drift.txt"], check=True)
    subprocess.run(["git", "commit", "-m", "advance fixture head"], check=True)
if args[:3] == ["run", "hk-movie-rag", "verify-rag-bundle"]:
    print(json.dumps({
        "valid": True,
        "movie_count": 4658,
        "poster_row_count": 4658,
        "primary_poster_row_count": 4658,
        "approved_poster_object_count": 4545,
        "unavailable_poster_row_count": 113,
        "document_count": 2,
        "pdf_passage_count": 6,
        "embedding_dimension": 768,
        "embedding_model": "gemini-embedding-2",
    }))
elif args[:3] not in (
    ["run", "hk-movie-rag", "verify-release"],
    ["run", "hk-movie-rag", "build-rag-bundle"],
):
    raise SystemExit(8)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    fake_gcloud = bin_dir / "fake_gcloud.py"
    fake_gcloud.write_text(
        r"""
import hashlib
import json
import os
import pathlib
import sys

args = sys.argv[1:]
key = tuple(item for item in args if not item.startswith("--"))
scenario = os.environ["FAKE_DEPLOY_SCENARIO"]
event_log = pathlib.Path(os.environ["FAKE_EVENT_LOG"])
prior = []
if event_log.exists():
    prior = [json.loads(line) for line in event_log.read_text(encoding="utf-8").splitlines()]
with event_log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "tool": "gcloud",
        "args": args,
        "ambient_google": {
            name: os.environ.get(name)
            for name in ("GOOGLE_API_KEY", "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_PROJECT")
        },
        "test_mode": os.environ.get("RAG_DEMO_TEST_MODE"),
    }) + "\n")

project = "motionexpaiweb"
bucket = "motionexpaiweb-880586285913-hk-movie-rag-release"
bundle_dir = pathlib.Path(os.environ["FAKE_BUNDLE_DIR"])
manifest_uri = f"gs://{bucket}/rag/v1.2-demo-mvp1/rag_release_manifest.json"
bundle_uri = f"gs://{bucket}/rag/v1.2-demo-mvp1/rag_bundle.jsonl"
new_revision = "hk-movie-rag-demo-00006-new"
default_revision = "hk-movie-rag-demo-00001-test"
old_revision = "hk-movie-rag-demo-00004-old"
immutable_image = (
    "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + "a" * 64
)

def object_value(uri):
    local = bundle_dir / ("rag_release_manifest.json" if uri == manifest_uri else "rag_bundle.jsonl")
    digest = hashlib.sha256(local.read_bytes()).hexdigest()
    if scenario in {"drift", "metadata-wrong-hash"} and uri == manifest_uri:
        digest = "0" * 64
    value = {
        "custom_fields": {"sha256": digest},
        "size": str(local.stat().st_size),
        "content_type": "application/json" if uri == manifest_uri else "application/x-ndjson",
        "cache_control": "no-store",
    }
    if scenario == "legacy-metadata":
        value["metadata"] = value.pop("custom_fields")
    elif scenario == "metadata-both":
        value["metadata"] = {"sha256": digest}
    elif scenario == "metadata-missing":
        value.pop("custom_fields")
    elif scenario == "metadata-null":
        value["custom_fields"] = None
    elif scenario == "metadata-scalar":
        value["custom_fields"] = digest
    elif scenario == "metadata-array":
        value["custom_fields"] = [{"sha256": digest}]
    elif scenario == "metadata-extra-key":
        value["custom_fields"]["undeclared"] = "not-allowed"
    elif scenario == "metadata-wrong-size":
        value["size"] = str(local.stat().st_size + 1)
    elif scenario == "metadata-wrong-content-type":
        value["content_type"] = "application/octet-stream"
    elif scenario == "metadata-wrong-cache-control":
        value["cache_control"] = "public,max-age=3600"
    return value

def require_separate_argv(flag):
    if any(item.startswith(flag + "=") for item in args):
        print(f"{flag} was passed in equals form", file=sys.stderr)
        raise SystemExit(9)
    if flag not in args or args.index(flag) + 1 >= len(args):
        print(f"{flag} value was not passed as separate argv", file=sys.stderr)
        raise SystemExit(9)
    return args[args.index(flag) + 1]

if key[:4] == ("artifacts", "docker", "images", "describe") and any(
    item.startswith("--location") for item in args
):
    print("unsupported --location", file=sys.stderr)
    raise SystemExit(9)
if key[:3] == ("storage", "objects", "update") or "delete" in key:
    print("forbidden mutation", file=sys.stderr)
    raise SystemExit(9)
if "--public-access-prevention=unspecified" in args:
    print("forbidden public access", file=sys.stderr)
    raise SystemExit(9)

if key[:3] == ("storage", "buckets", "describe"):
    value = {
        "name": bucket,
        "location": "US-CENTRAL1",
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
    }
elif key[:3] == ("storage", "objects", "describe"):
    uri = key[3]
    already_uploaded = any(
        event["tool"] == "gcloud"
        and event["args"][:2] == ["storage", "cp"]
        and uri in event["args"]
        for event in prior
    )
    if scenario == "fresh" and not already_uploaded:
        print("ERROR: HTTP 404 not found", file=sys.stderr)
        raise SystemExit(1)
    object_description = object_value(uri)
    if scenario == "description-array-singleton":
        value = [object_description]
    elif scenario == "description-array-multiple":
        value = [object_description, object_description]
    else:
        value = object_description
elif key[:2] == ("storage", "cp"):
    value = {}
elif key[:2] == ("storage", "rsync"):
    value = {}
elif key[:2] == ("storage", "ls"):
    for index in range(4545):
        print(f"gs://{bucket}/assets/posters/derived/T{index:05d}.webp")
    if scenario == "prefix-extra":
        print(f"gs://{bucket}/assets/posters/derived/rogue.txt")
    raise SystemExit(0)
elif key[:2] == ("builds", "submit"):
    if scenario == "windows-colon-argv":
        require_separate_argv("--tag")
    context = pathlib.Path(key[2]).resolve()
    repo = pathlib.Path(os.environ["FAKE_REPO_ROOT"]).resolve()
    forbidden = [
        context / "src" / ".env",
        context / "src" / "nested" / "private.pem",
        context / "src" / "key.json",
        context / "credentials" / "service-account.json",
        context / ".git",
    ]
    if context == repo or not (context / "src" / "app.py").is_file() or any(
        path.exists() for path in forbidden
    ):
        print("build context is not the clean committed archive", file=sys.stderr)
        raise SystemExit(9)
    value = {}
elif key[:4] == ("artifacts", "docker", "images", "describe"):
    value = {"image_summary": {"digest": "sha256:" + "a" * 64}}
elif key[:3] == ("secrets", "versions", "list"):
    if key[3] != "hk-rag-demo-key":
        print("unexpected secret inventory", file=sys.stderr)
        raise SystemExit(9)
    version = {
        "name": "projects/880586285913/secrets/hk-rag-demo-key/versions/3",
        "state": "ENABLED",
    }
    if scenario == "secret-version-ambiguous":
        value = [
            version,
            {
                "name": "projects/880586285913/secrets/hk-rag-demo-key/versions/4",
                "state": "ENABLED",
            },
        ]
    elif scenario == "secret-version-disabled":
        version["state"] = "DISABLED"
        value = [version]
    elif scenario == "secret-version-malformed":
        version["name"] = "projects/880586285913/secrets/hk-rag-demo-key/versions/latest"
        value = [version]
    else:
        value = [version]
elif key[:3] == ("sql", "instances", "describe"):
    value = {"connectionName": f"{project}:us-central1:hk-movie-rag-pg"}
elif key[:4] == ("run", "jobs", "executions", "list"):
    job_name = next(item.split("=", 1)[1] for item in args if item.startswith("--job="))
    if scenario == "job-active":
        value = [{
            "metadata": {"name": f"{job_name}-live1"},
            "completionStatus": "EXECUTION_RUNNING",
        }]
    else:
        value = []
elif key[:3] == ("run", "jobs", "deploy"):
    if scenario == "windows-colon-argv":
        for flag in (
            "--image",
            "--set-cloudsql-instances",
            "--set-env-vars",
            "--set-secrets",
            "--args",
        ):
            require_separate_argv(flag)
    value = {}
elif key[:3] == ("run", "jobs", "execute"):
    job_name = key[3]
    execution_id = f"{job_name}-abcde"
    full_name = "projects/motionexpaiweb/locations/us-central1/jobs/" \
                f"{job_name}/executions/{execution_id}"
    if scenario == "existing":
        value = {"name": full_name}
    elif scenario == "job-wrong-name":
        value = {"metadata": {"name": "other-job-abcde"}}
    elif scenario == "job-ambiguous-name":
        value = {
            "name": full_name,
            "metadata": {"name": f"{job_name}-fghij"},
        }
    else:
        value = {"metadata": {"name": execution_id}}
elif key[:4] == ("run", "jobs", "executions", "describe"):
    execution_id = key[4]
    job_name = execution_id.rsplit("-", 1)[0]
    prior_describes = sum(
        event["tool"] == "gcloud"
        and event["args"][:4] == ["run", "jobs", "executions", "describe"]
        and event["args"][4] == execution_id
        for event in prior
    )
    if scenario == "job-failure" and job_name == "hk-movie-rag-ingest":
        status = "False"
    elif scenario == "poster-job-failure" and job_name == "hk-movie-rag-poster-verify":
        status = "False"
    elif scenario == "job-timeout" or prior_describes == 0:
        status = "Unknown"
    else:
        status = "True"
    if scenario == "existing":
        state = "CONDITION_SUCCEEDED" if status == "True" else "CONDITION_RECONCILING"
        value = {
            "name": "projects/motionexpaiweb/locations/us-central1/jobs/"
                    f"{job_name}/executions/{key[4]}",
            "conditions": [{"type": "Completed", "state": state}],
        }
    else:
        value = {
            "metadata": {"name": key[4]},
            "status": {"conditions": [{"type": "Completed", "status": status}]},
        }
elif key[:2] == ("run", "deploy"):
    if scenario == "windows-colon-argv":
        for flag in (
            "--image",
            "--set-cloudsql-instances",
            "--set-env-vars",
            "--set-secrets",
        ):
            require_separate_argv(flag)
    value = {}
elif key[:3] == ("run", "services", "update-traffic"):
    value = {}
elif key[:3] == ("run", "services", "describe"):
    annotations = {"run.googleapis.com/invoker-iam-disabled": "true"}
    if scenario == "service-annotation-false":
        annotations["run.googleapis.com/invoker-iam-disabled"] = "false"
    elif scenario == "service-annotation-missing":
        annotations = {}
    traffic_updated = any(
        event["tool"] == "gcloud"
        and event["args"][:4]
        == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
        and "--to-latest" in event["args"]
        for event in prior
    )
    if scenario == "pinned-old-traffic" and not traffic_updated:
        latest_created = new_revision
        latest_ready = "hk-movie-rag-demo-00005-stale"
        traffic = [{"revisionName": old_revision, "percent": 100}]
    else:
        latest_created = new_revision if scenario.startswith("service-") else default_revision
        latest_ready = latest_created
        traffic = [{"revisionName": latest_ready, "percent": 100}]
    if scenario == "pinned-old-traffic" and traffic_updated:
        latest_created = new_revision
        latest_ready = new_revision
        traffic = [{"revisionName": new_revision, "percent": 100}]
    elif scenario == "service-latest-mismatch":
        latest_created = new_revision
        latest_ready = "hk-movie-rag-demo-00005-stale"
        traffic = [{"revisionName": latest_created, "percent": 100}]
    elif scenario == "service-traffic-old":
        traffic = [{"revisionName": old_revision, "percent": 100}]
    elif scenario == "service-traffic-split":
        traffic = [
            {"revisionName": latest_ready, "percent": 90},
            {"revisionName": old_revision, "percent": 10},
        ]
    elif scenario == "service-traffic-tagged":
        traffic = [{"revisionName": latest_ready, "percent": 100, "tag": "stable"}]
    value = {
        "metadata": {"annotations": annotations},
        "status": {
            "url": "https://hk-movie-rag-demo-abc-uc.a.run.app",
            "latestCreatedRevisionName": latest_created,
            "latestReadyRevisionName": latest_ready,
            "traffic": traffic,
        },
    }
elif key[:3] == ("run", "revisions", "describe"):
    requested_revision = key[3]
    revision_name = requested_revision
    ready_status = "True"
    image = immutable_image
    if scenario == "revision-name-mismatch":
        revision_name = old_revision
    elif scenario == "revision-not-ready":
        ready_status = "False"
    elif scenario == "revision-image-mismatch":
        image = image.replace("a" * 64, "b" * 64)
    value = {
        "metadata": {"name": revision_name},
        "spec": {"containers": [{"image": image}]},
        "status": {"conditions": [{"type": "Ready", "status": ready_status}]},
    }
else:
    print(json.dumps({"unexpected": args}), file=sys.stderr)
    raise SystemExit(9)
print(json.dumps(value))
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (bin_dir / "uv.ps1").write_text(
        f'& "{sys.executable}" "{fake_uv}" @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )
    (bin_dir / "gcloud.ps1").write_text(
        f'& "{sys.executable}" "{fake_gcloud}" @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )


@pytest.fixture(scope="module")
def deploy_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    temp = tmp_path_factory.mktemp("full-deploy")
    repo = temp / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    (repo / "config" / "rag_demo.yaml").write_text("fixture: true\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("SAFE = True\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        ".env\n*.pem\nkey.json\n*_key.json\ncredentials/\n", encoding="utf-8"
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    (repo / "src" / ".env").write_text("SECRET=ignored\n", encoding="utf-8")
    (repo / "src" / "nested").mkdir()
    (repo / "src" / "nested" / "private.pem").write_text("ignored pem\n", encoding="utf-8")
    (repo / "src" / "key.json").write_text('{"ignored":"key"}\n', encoding="utf-8")
    (repo / "credentials").mkdir()
    (repo / "credentials" / "service-account.json").write_text(
        '{"ignored":"credential"}\n', encoding="utf-8"
    )
    source = temp / "source"
    bundle_dir, movie_ids = _write_release_fixture(source)
    bin_dir = temp / "bin"
    bin_dir.mkdir()
    _write_fake_tools(bin_dir)
    return {
        "script": script_dir / DEPLOY.name,
        "source": source,
        "bundle_dir": bundle_dir,
        "movie_ids": movie_ids,
        "bin": bin_dir,
        "temp": temp,
    }


def _run_apply(
    fixture: dict[str, object], scenario: str
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
    temp = fixture["temp"]
    assert isinstance(temp, Path)
    log = temp / f"events-{scenario}.jsonl"
    log.unlink(missing_ok=True)
    env = os.environ.copy()
    env["PATH"] = f"{fixture['bin']}{os.pathsep}{env['PATH']}"
    env["FAKE_DEPLOY_SCENARIO"] = scenario
    env["FAKE_EVENT_LOG"] = str(log)
    env["FAKE_BUNDLE_DIR"] = str(fixture["bundle_dir"])
    env["FAKE_REPO_ROOT"] = str(Path(fixture["script"]).parents[2])
    env["RAG_DEMO_TEST_MODE"] = "offline-fake-gcloud"
    env["GOOGLE_API_KEY"] = "must-not-reach-gcloud"
    env["GOOGLE_CLOUD_LOCATION"] = "wrong-location"
    env["GOOGLE_CLOUD_PROJECT"] = "wrong-project"
    result = subprocess.run(
        [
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
            "-BundleDirectory",
            str(fixture["bundle_dir"]),
            "-TestJobPollMilliseconds",
            "10",
            "-TestJobDeadlineSeconds",
            "1",
            "-Apply",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return result, events


def test_deploy_processes_have_bounded_redacted_deadlines() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert ".WaitForExit()" not in source
    assert source.count("WaitForExit($TimeoutSeconds * 1000)") >= 2
    assert "failed without exposing command output" in source


def test_current_sdk_accepts_immutable_storage_preconditions() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    for command in ([gcloud, "storage", "cp", "--help"], [gcloud, "storage", "rsync", "--help"]):
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "--if-generation-match" in result.stdout


def test_current_sdk_supports_nonblocking_job_start_list_and_describe() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    expectations = [
        ([gcloud, "run", "jobs", "execute", "--help"], ["--async", "--wait"]),
        ([gcloud, "run", "jobs", "executions", "list", "--help"], ["--job"]),
        ([gcloud, "run", "jobs", "executions", "describe", "--help"], ["EXECUTION"]),
    ]
    for command, expected in expectations:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        synopsis = result.stdout.split("DESCRIPTION", 1)[0]
        assert all(flag in synopsis for flag in expected)

    source = DEPLOY.read_text(encoding="utf-8")
    execute_block = source.split("'run', 'jobs', 'execute'", 1)[1].split(")", 1)[0]
    assert "--wait" not in execute_block and "--async" not in execute_block
    assert "'run', 'jobs', 'executions', 'list'" in source
    assert "'run', 'jobs', 'executions', 'describe'" in source


def test_current_sdk_supports_disabling_the_invoker_iam_check() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    result = subprocess.run(
        [gcloud, "run", "deploy", "--help"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "--[no-]invoker-iam-check" in result.stdout


def test_service_deploy_disables_invoker_check_without_public_iam_grant() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    service_block = source.split("'run', 'deploy', $service", 1)[1].split(")", 1)[0]
    assert "--no-invoker-iam-check" in service_block
    assert "--allow-unauthenticated" not in service_block
    assert "allUsers" not in source


def test_image_tag_and_archive_share_one_full_immutable_commit() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert "'rev-parse', '--verify', 'HEAD^{commit}'" in source
    assert "'^(?:[0-9a-f]{40}|[0-9a-f]{64})$'" in source
    assert "$gitSha = $gitCommit.Substring(0, 12)" in source
    archive_block = source.split("'archive', '--format=zip'", 1)[1].split(")", 1)[0]
    assert "$gitCommit" in archive_block
    assert "'HEAD'" not in archive_block


def test_deploy_rejects_tracked_and_staged_dirt_before_archive(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    config = repo / "config" / "rag_demo.yaml"
    config.write_text("fixture: clean\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    source = tmp_path / "source"
    source.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "gcloud-called"
    (fake_bin / "gcloud.ps1").write_text(
        f'Set-Content -LiteralPath "{marker}" -Value called\nexit 97\n', encoding="utf-8"
    )
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                _powershell(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(script_dir / DEPLOY.name),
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

    config.write_text("fixture: tracked-dirty\n", encoding="utf-8")
    tracked = run()
    assert tracked.returncode != 0
    assert "clean worktree" in tracked.stderr
    assert not marker.exists()

    _git(repo, "add", str(config.relative_to(repo)))
    staged = run()
    assert staged.returncode != 0
    assert "clean worktree" in staged.stderr
    assert not marker.exists()


def test_deploy_fails_before_gcp_when_head_advances_after_capture(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "head-advance")
    assert result.returncode != 0
    assert "source commit changed" in result.stderr
    assert not any(event["tool"] == "gcloud" for event in events)


@pytest.mark.parametrize("scenario", ["fresh", "existing", "legacy-metadata"])
def test_full_fake_deploy_apply_is_immutable_ordered_and_redacted(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["poster_object_count"] == 4_545
    assert report["access_code"] == "[SECRET_MANAGER:hk-rag-demo-key]"
    assert report["job_execution"] == "hk-movie-rag-ingest-abcde"
    assert report["poster_verify_execution"] == "hk-movie-rag-poster-verify-abcde"
    assert "secret" not in result.stderr.lower()

    gcloud_calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    gcloud_events = [event for event in events if event["tool"] == "gcloud"]
    assert all(set(event["ambient_google"].values()) == {None} for event in gcloud_events)
    assert all(event["test_mode"] == "offline-fake-gcloud" for event in gcloud_events)
    cp_calls = [call for call in gcloud_calls if call[:2] == ["storage", "cp"]]
    assert len(cp_calls) == (2 if scenario == "fresh" else 0)
    assert all("--if-generation-match=0" in call for call in cp_calls)
    assert all("/rag/v1.2-demo-mvp1/" in call[3] for call in cp_calls)
    assert not any("/rag/v1.2-demo/" in argument for call in cp_calls for argument in call)
    rsync = next(call for call in gcloud_calls if call[:2] == ["storage", "rsync"])
    assert "--checksums-only" in rsync
    assert "--if-generation-match=0" in rsync
    assert not any(call[:3] == ["storage", "objects", "update"] for call in gcloud_calls)
    assert not any("delete" in call for call in gcloud_calls)
    service_deploy = next(
        call for call in gcloud_calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    assert "--no-invoker-iam-check" in service_deploy
    assert "--allow-unauthenticated" not in service_deploy
    assert all("allUsers" not in argument for call in gcloud_calls for argument in call)
    build_call = next(call for call in gcloud_calls if call[:2] == ["builds", "submit"])
    build_context = Path(build_call[2])
    assert build_context != Path(deploy_fixture["script"]).parents[2]
    assert not build_context.exists()
    execute_calls = [call for call in gcloud_calls if call[:3] == ["run", "jobs", "execute"]]
    assert [call[3] for call in execute_calls] == [
        "hk-movie-rag-ingest",
        "hk-movie-rag-poster-verify",
    ]
    for execute_call in execute_calls:
        job_name = execute_call[3]
        execution_list_index = next(
            index
            for index, call in enumerate(gcloud_calls)
            if call[:4] == ["run", "jobs", "executions", "list"]
            and f"--job={job_name}" in call
        )
        execution_start_index = gcloud_calls.index(execute_call)
        assert execution_list_index < execution_start_index
        assert "--wait" not in execute_call and "--async" not in execute_call
    describe_calls = [
        call for call in gcloud_calls if call[:4] == ["run", "jobs", "executions", "describe"]
    ]
    assert len(describe_calls) == 4
    assert {call[4] for call in describe_calls} == {
        "hk-movie-rag-ingest-abcde",
        "hk-movie-rag-poster-verify-abcde",
    }

    first_gcloud = next(index for index, event in enumerate(events) if event["tool"] == "gcloud")
    assert [event["args"][2] for event in events[:first_gcloud]] == [
        "verify-release",
        "build-rag-bundle",
        "verify-rag-bundle",
    ]
    prefixes = [tuple(call[:3]) for call in gcloud_calls]
    assert prefixes.index(("storage", "buckets", "describe")) < prefixes.index(
        ("storage", "rsync", str(deploy_fixture["source"]) + "\\assets\\posters\\derived")
    )
    assert prefixes.index(("builds", "submit", str(build_context))) < prefixes.index(
        ("run", "jobs", "deploy")
    )
    verifier_execute_index = next(
        index
        for index, call in enumerate(gcloud_calls)
        if call[:4] == ["run", "jobs", "execute", "hk-movie-rag-poster-verify"]
    )
    assert verifier_execute_index < prefixes.index(
        ("run", "deploy", "hk-movie-rag-demo")
    )
    assert prefixes.index(("run", "deploy", "hk-movie-rag-demo")) < prefixes.index(
        ("run", "services", "describe")
    )


def test_deploy_routes_pinned_old_traffic_to_new_ready_revision(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if deploy trusts stale ready state instead of serving the new revision."""
    result, events = _run_apply(deploy_fixture, "pinned-old-traffic")
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["revision"] == "hk-movie-rag-demo-00006-new"

    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    deploy_index = next(
        index
        for index, call in enumerate(calls)
        if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    traffic_indexes = [
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
    ]
    assert len(traffic_indexes) == 1
    traffic_call = calls[traffic_indexes[0]]
    assert traffic_call == [
        "run",
        "services",
        "update-traffic",
        "hk-movie-rag-demo",
        "--to-latest",
        "--region=us-central1",
        "--project=motionexpaiweb",
        "--quiet",
    ]
    service_index = next(
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "services", "describe", "hk-movie-rag-demo"]
    )
    revision_call = next(
        call
        for call in calls
        if call[:4]
        == ["run", "revisions", "describe", "hk-movie-rag-demo-00006-new"]
    )
    assert "--region=us-central1" in revision_call
    assert "--project=motionexpaiweb" in revision_call
    assert deploy_index < traffic_indexes[0] < service_index


@pytest.mark.parametrize(
    ("scenario", "error_fragment"),
    [
        ("service-latest-mismatch", "latest created revision"),
        ("service-traffic-old", "traffic"),
        ("service-traffic-split", "traffic"),
        ("service-traffic-tagged", "traffic"),
        ("revision-name-mismatch", "revision identity"),
        ("revision-not-ready", "not Ready"),
        ("revision-image-mismatch", "immutable image"),
    ],
)
def test_deploy_fails_closed_on_ambiguous_or_unserved_latest_revision(
    deploy_fixture: dict[str, object], scenario: str, error_fragment: str
) -> None:
    """Breaks if final service and revision evidence can disagree with the deployment."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    assert error_fragment in result.stderr
    assert not result.stdout.strip()
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert any(
        call[:4] == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
        for call in calls
    )


def test_colon_bearing_cloud_build_and_cloud_run_values_use_separate_windows_argv(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "windows-colon-argv")
    assert result.returncode == 0, result.stdout + result.stderr

    repo = Path(deploy_fixture["script"]).parents[2]
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    ).stdout.strip()
    expected_image = "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo:" + commit[:12]
    immutable_image = (
        "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + "a" * 64
    )
    gcloud_calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    build_call = next(call for call in gcloud_calls if call[:2] == ["builds", "submit"])
    job_call = next(
        call
        for call in gcloud_calls
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-ingest"]
    )
    verifier_job_call = next(
        call
        for call in gcloud_calls
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-poster-verify"]
    )
    service_call = next(
        call for call in gcloud_calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    connection = "motionexpaiweb:us-central1:hk-movie-rag-pg"
    expected_job_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection},"
            "RAG_GCP_PROJECT_ID=motionexpaiweb,RAG_VERTEX_LOCATION=global"
        ),
        "--set-secrets": "DB_PASSWORD=hk-rag-db-password:latest",
        "--args": (
            "ingest-rag-bundle,gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
            "rag/v1.2-demo-mvp1/rag_release_manifest.json,"
            "--require-existing-active,--require-embedded,0,--require-skipped,4664"
        ),
    }
    expected_verifier_job_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection},"
            "GOOGLE_CLOUD_PROJECT=motionexpaiweb"
        ),
        "--set-secrets": "DB_PASSWORD=hk-rag-db-password:latest",
        "--args": (
            "verify-poster-fleet,--release-id,v1.2-demo,--bucket,"
            "motionexpaiweb-880586285913-hk-movie-rag-release,--workers,16"
        ),
    }
    expected_service_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "GOOGLE_CLOUD_PROJECT=motionexpaiweb,VERTEX_LOCATION=global,"
            "RAG_RELEASE_ID=v1.2-demo,RAG_EMBEDDING_MODEL=gemini-embedding-2,"
            "RAG_EMBEDDING_DIMENSION=768,RAG_GENERATION_MODEL=gemini-3.5-flash-lite,"
            "RAG_RELEASE_BUCKET=motionexpaiweb-880586285913-hk-movie-rag-release,"
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection}"
        ),
        "--set-secrets": (
            "DB_PASSWORD=hk-rag-db-password:latest,RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:3"
        ),
    }

    def assert_separate_values(call: list[str], expected: dict[str, str]) -> None:
        for flag, value in expected.items():
            index = call.index(flag)
            assert call[index + 1] == value
            assert not any(argument.startswith(flag + "=") for argument in call)

    assert_separate_values(build_call, {"--tag": expected_image})
    assert_separate_values(job_call, expected_job_values)
    assert_separate_values(verifier_job_call, expected_verifier_job_values)
    assert_separate_values(service_call, expected_service_values)
    assert "--project=motionexpaiweb" in build_call
    assert "--project=motionexpaiweb" in job_call
    assert "--project=motionexpaiweb" in verifier_job_call
    assert "--project=motionexpaiweb" in service_call


def test_deploy_resolves_one_enabled_numeric_demo_secret_version_without_payload_access(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if deployment binds latest, reads the code, or skips enabled-version ambiguity."""
    result, events = _run_apply(deploy_fixture, "fresh")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    version_lists = [call for call in calls if call[:3] == ["secrets", "versions", "list"]]
    assert len(version_lists) == 1
    assert version_lists[0][3] == "hk-rag-demo-key"
    assert "--filter=state=ENABLED" in version_lists[0]
    assert not any(call[:3] == ["secrets", "versions", "access"] for call in calls)
    service = next(call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"])
    bindings = service[service.index("--set-secrets") + 1]
    assert "RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:3" in bindings.split(",")
    assert "RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:latest" not in bindings


@pytest.mark.parametrize(
    "scenario",
    [
        "secret-version-ambiguous",
        "secret-version-disabled",
        "secret-version-malformed",
    ],
)
def test_deploy_fails_closed_on_ambiguous_disabled_or_malformed_demo_secret_version(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if a non-unique enabled numeric code version can receive service traffic."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] == ["run", "deploy"] for call in calls)
    assert not any(call[:3] == ["secrets", "versions", "access"] for call in calls)


@pytest.mark.parametrize("scenario", ["drift", "prefix-extra"])
def test_deploy_fails_closed_on_immutable_or_reserved_prefix_drift(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    if scenario == "drift":
        assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize(
    "scenario",
    [
        "metadata-both",
        "metadata-missing",
        "metadata-null",
        "metadata-scalar",
        "metadata-array",
        "metadata-extra-key",
        "metadata-wrong-hash",
        "metadata-wrong-size",
        "metadata-wrong-content-type",
        "metadata-wrong-cache-control",
    ],
)
def test_deploy_rejects_ambiguous_malformed_or_drifted_object_metadata(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if immutable object verification accepts a non-exact GCS description."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize("scenario", ["description-array-singleton", "description-array-multiple"])
def test_deploy_rejects_top_level_array_object_descriptions(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if PowerShell pipeline enumeration disguises a JSON array as one object."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize(
    "scenario",
    [
        "job-failure",
        "job-timeout",
        "job-active",
        "job-wrong-name",
        "job-ambiguous-name",
    ],
)
def test_deploy_prevents_overlapping_job_and_fails_on_terminal_or_deadline(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    execution_starts = [call for call in calls if call[:3] == ["run", "jobs", "execute"]]
    if scenario == "job-active":
        assert not execution_starts
    else:
        assert len(execution_starts) == 1
        if scenario in {"job-failure", "job-timeout"}:
            assert "hk-movie-rag-ingest-abcde" in result.stderr
    if scenario == "job-wrong-name":
        assert "outside the exact job scope" in result.stderr
    if scenario == "job-ambiguous-name":
        assert "ambiguous execution identities" in result.stderr
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


def test_deploy_propagates_poster_verifier_failure_before_service_promotion(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if a failed exhaustive fleet job can still promote service traffic."""
    result, events = _run_apply(deploy_fixture, "poster-job-failure")
    assert result.returncode != 0
    assert "hk-movie-rag-poster-verify-abcde" in result.stderr
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


def test_deploy_initial_ingest_failure_has_no_retry_path_to_wash_acceptance(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if a failed precondition/count run can retry after mutating the release active."""
    result, events = _run_apply(deploy_fixture, "job-failure")
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    ingest_job = next(
        call
        for call in calls
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-ingest"]
    )
    assert "--max-retries=0" in ingest_job
    args_value = ingest_job[ingest_job.index("--args") + 1]
    assert "--require-existing-active" in args_value.split(",")
    assert len(
        [
            call
            for call in calls
            if call[:4] == ["run", "jobs", "execute", "hk-movie-rag-ingest"]
        ]
    ) == 1
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


@pytest.mark.parametrize("scenario", ["service-annotation-false", "service-annotation-missing"])
def test_deploy_fails_closed_when_invoker_check_annotation_is_not_true(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    assert "invoker IAM check" in result.stderr
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    service_deploys = [call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]]
    assert len(service_deploys) == 1
    assert "--no-invoker-iam-check" in service_deploys[0]
    assert not any("allUsers" in argument for call in calls for argument in call)
