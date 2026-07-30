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
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_EVENT_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({"tool": "uv", "args": args}) + "\n")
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
    stream.write(json.dumps({"tool": "gcloud", "args": args}) + "\n")

project = "motionexpaiweb"
bucket = "motionexpaiweb-880586285913-hk-movie-rag-release"
bundle_dir = pathlib.Path(os.environ["FAKE_BUNDLE_DIR"])
manifest_uri = f"gs://{bucket}/rag/v1.2-demo/rag_release_manifest.json"
bundle_uri = f"gs://{bucket}/rag/v1.2-demo/rag_bundle.jsonl"

def object_value(uri):
    local = bundle_dir / ("rag_release_manifest.json" if uri == manifest_uri else "rag_bundle.jsonl")
    digest = hashlib.sha256(local.read_bytes()).hexdigest()
    if scenario == "drift" and uri == manifest_uri:
        digest = "0" * 64
    return {
        "metadata": {"sha256": digest},
        "size": str(local.stat().st_size),
        "content_type": "application/json" if uri == manifest_uri else "application/x-ndjson",
        "cache_control": "no-store",
    }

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
    value = object_value(uri)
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
    value = {}
elif key[:4] == ("artifacts", "docker", "images", "describe"):
    value = {"image_summary": {"digest": "sha256:" + "a" * 64}}
elif key[:3] == ("sql", "instances", "describe"):
    value = {"connectionName": f"{project}:us-central1:hk-movie-rag-pg"}
elif key[:3] == ("run", "jobs", "deploy"):
    value = {}
elif key[:3] == ("run", "jobs", "execute"):
    value = {"metadata": {"name": "executions/fake-success"}}
elif key[:2] == ("run", "deploy"):
    value = {}
elif key[:3] == ("run", "services", "describe"):
    value = {"status": {
        "url": "https://hk-movie-rag-demo-abc-uc.a.run.app",
        "latestReadyRevisionName": "hk-movie-rag-demo-00001-test",
    }}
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
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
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


@pytest.mark.parametrize("scenario", ["fresh", "existing"])
def test_full_fake_deploy_apply_is_immutable_ordered_and_redacted(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["poster_object_count"] == 4_545
    assert report["access_code"] == "[SECRET_MANAGER:hk-rag-demo-key]"
    assert "secret" not in result.stderr.lower()

    gcloud_calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    cp_calls = [call for call in gcloud_calls if call[:2] == ["storage", "cp"]]
    assert len(cp_calls) == (2 if scenario == "fresh" else 0)
    assert all("--if-generation-match=0" in call for call in cp_calls)
    rsync = next(call for call in gcloud_calls if call[:2] == ["storage", "rsync"])
    assert "--checksums-only" in rsync
    assert "--if-generation-match=0" in rsync
    assert not any(call[:3] == ["storage", "objects", "update"] for call in gcloud_calls)
    assert not any("delete" in call for call in gcloud_calls)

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
    assert prefixes.index(
        ("builds", "submit", str(Path(deploy_fixture["script"]).parents[2]))
    ) < prefixes.index(("run", "jobs", "deploy"))
    assert prefixes.index(("run", "jobs", "execute")) < prefixes.index(
        ("run", "deploy", "hk-movie-rag-demo")
    )
    assert prefixes.index(("run", "deploy", "hk-movie-rag-demo")) < prefixes.index(
        ("run", "services", "describe")
    )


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
