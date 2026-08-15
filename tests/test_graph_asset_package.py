"""Built-package parity contracts for the local Graph Atlas runtime."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

_ESM_PACKAGE_PATH = "hk_movie_rag/static/cytoscape-3.34.0.esm.min.mjs"
_LICENSE_PACKAGE_PATH = "hk_movie_rag/static/cytoscape-3.34.0.LICENSE.txt"
_AUTHORITY_PACKAGE_PATH = "hk_movie_rag/authorities/graph_atlas_assets_v1.json"
_EXPECTED_ESM_SIZE = 433_927
_EXPECTED_INTEGRITY = "sha512-62rNSrioXw93uliKFBwjukeQyeWwH2PqDrTac31r2P6464u3AUvTk0xS4LVvT251g7IgkFunrI48ZEZGjywSOg=="
_EXPECTED_SHASUM = "5fbe2eb1cf76b070a8ecd5647c35f65aa097c9c6"
_BUILD_TIMEOUT_SECONDS = 240
_REQUIRED_RUNTIME_PACKAGE_MEMBERS = frozenset(
    {
        "hk_movie_rag/authorities/__init__.py",
        "hk_movie_rag/authorities/graph_atlas_assets_v1.json",
        "hk_movie_rag/authorities/kg_projection_v1_2_kg1.json",
        "hk_movie_rag/authorities/poster_serving_authority_v1.json",
        "hk_movie_rag/policies/__init__.py",
        "hk_movie_rag/policies/general_relevance_golden.jsonl",
        "hk_movie_rag/policies/general_relevance_policy.json",
        "hk_movie_rag/policies/kg_normalization_v1.json",
        "hk_movie_rag/policies/kg_recommendation_v1.json",
        "hk_movie_rag/schemas/__init__.py",
        "hk_movie_rag/schemas/kg_alias.schema.json",
        "hk_movie_rag/schemas/kg_edge.schema.json",
        "hk_movie_rag/schemas/kg_entity.schema.json",
        "hk_movie_rag/schemas/kg_projection_manifest.schema.json",
        "hk_movie_rag/schemas/rag_release_manifest.schema.json",
        "hk_movie_rag/migrations/__init__.py",
        "hk_movie_rag/migrations/0001_rag_demo.sql",
        "hk_movie_rag/migrations/0002_movie_facets.sql",
        "hk_movie_rag/migrations/0003_poster_byte_ceiling.sql",
        "hk_movie_rag/migrations/0004_knowledge_graph.sql",
        "hk_movie_rag/static/api.js",
        "hk_movie_rag/static/app.js",
        "hk_movie_rag/static/chat.js",
        "hk_movie_rag/static/graph-atlas.js",
        "hk_movie_rag/static/graph-canvas.js",
        "hk_movie_rag/static/graph-explanation.js",
        "hk_movie_rag/static/graph-inspector.js",
        "hk_movie_rag/static/graph-state.js",
        "hk_movie_rag/static/index.html",
        "hk_movie_rag/static/styles.css",
        _ESM_PACKAGE_PATH,
        _LICENSE_PACKAGE_PATH,
    }
)
_REQUIRED_RUNTIME_SOURCE_MEMBERS = frozenset(
    f"src/{member_name}" for member_name in _REQUIRED_RUNTIME_PACKAGE_MEMBERS
)
_FORBIDDEN_ROOTS = frozenset(
    {
        ".superpowers",
        "1-1500posters",
        "FinalDelivery_2026-07-16",
        "artifacts",
        "posters",
        "posters1",
    }
)
_ALLOWED_RELEASE_MANIFEST = "data/release/v1.2/release_manifest.json"


def _expected_authority(esm: bytes) -> dict[str, object]:
    return {
        "license": "MIT",
        "npm_integrity": _EXPECTED_INTEGRITY,
        "npm_package": "cytoscape",
        "npm_shasum": _EXPECTED_SHASUM,
        "path": "/static/cytoscape-3.34.0.esm.min.mjs",
        "sha256": hashlib.sha256(esm).hexdigest(),
        "size": _EXPECTED_ESM_SIZE,
        "source_path": f"src/{_ESM_PACKAGE_PATH}",
        "version": "3.34.0",
    }


def _tar_bytes(archive: tarfile.TarFile, member_name: str) -> bytes:
    extracted = archive.extractfile(member_name)
    assert extracted is not None, f"missing sdist member: {member_name}"
    return extracted.read()


def _tracked_source_with_packaging_canaries(root: Path, tmp_path: Path) -> Path:
    """Copy the tracked source and add ignored files that must never ship."""
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    source_root = tmp_path / "tracked-source"
    for relative_name in listing.stdout.split("\0"):
        if not relative_name:
            continue
        source = root / relative_name
        destination = source_root / relative_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    # Do not let this synthetic source inherit Git's ignore behavior: the
    # package configuration itself must reject every injected local canary.
    (source_root / ".gitignore").unlink()

    canaries = {
        "1-1500posters/raw.jpg": b"raw poster",
        "posters/posters/raw.jpg": b"raw poster",
        "posters1/raw.jpg": b"raw poster",
        "FinalDelivery_2026-07-16/release.csv": b"release source",
        "assets/generated/preview.webp": b"generated asset",
        "assets/posters/derived/movie.webp": b"generated poster",
        "data/generated/release.jsonl": b'{"generated": true}\n',
        "data/quarantine/rejected.csv": b"quarantine source",
        "data/release/v1.2/movies.csv": b"release source",
        "artifacts/kg/v1.2-kg1/kg_entities.jsonl": b'{"generated": true}\n',
        ".superpowers/generated/kg_edges.jsonl": b'{"generated": true}\n',
        "config/.env.production": b"API_KEY=secret\n",
        "config/service-account-prod.json": b'{"private_key": "secret"}\n',
        "nested/credentials/service-account.json": b'{"private_key": "secret"}\n',
        "nested/key.json": b'{"private_key": "secret"}\n',
        "nested/private.pem": b"secret\n",
        "nested/service_account_prod.json": b'{"private_key": "secret"}\n',
        "nested/team_key.json": b"secret\n",
        "web/node_modules/cytoscape/index.js": b"third-party dependency",
        "node_modules/cytoscape/index.js": b"third-party dependency",
        "credentials/service-account.json": b'{"private_key": "secret"}\n',
        ".env": b"API_KEY=secret\n",
        ".env.local": b"API_KEY=secret\n",
        "service-account-live.json": b'{"private_key": "secret"}\n',
        "service_account_live.json": b'{"private_key": "secret"}\n',
        "key.json": b'{"private_key": "secret"}\n',
        "team_key.json": b"secret\n",
        "private.pem": b"secret\n",
    }
    for relative_name, contents in canaries.items():
        destination = source_root / relative_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(contents)
    return source_root


def _forbidden_member_reason(member_name: str) -> str | None:
    """Classify unsafe archive members without relying on their root location."""
    parts = PurePosixPath(member_name).parts
    if not parts:
        return None
    name = parts[-1]
    if name == ".env.example" and parts == (".env.example",):
        return None
    if name == ".env" or name.startswith(".env."):
        return "environment file"
    if "credentials" in parts:
        return "credential directory"
    if "node_modules" in parts:
        return "node dependency"
    if any(
        fnmatch.fnmatchcase(name, pattern)
        for pattern in (
            "service-account*.json",
            "service_account*.json",
            "key.json",
            "*_key.json",
            "*.pem",
        )
    ):
        return "credential filename"
    if parts[0] in _FORBIDDEN_ROOTS:
        return "forbidden source root"
    if len(parts) >= 2 and parts[:2] in {
        ("assets", "generated"),
        ("assets", "posters"),
        ("data", "generated"),
        ("data", "quarantine"),
    }:
        return "generated or quarantined source"
    if (
        parts[0] == "data"
        and len(parts) >= 2
        and parts[1] == "release"
        and member_name != _ALLOWED_RELEASE_MANIFEST
    ):
        return "non-manifest release data"
    return None


def _assert_wheel_distribution_contract(member_names: set[str]) -> None:
    """Breaks if the installed runtime omits reviewed assets or leaks local inputs."""
    assert _REQUIRED_RUNTIME_PACKAGE_MEMBERS <= member_names
    assert not {
        member_name: _forbidden_member_reason(member_name)
        for member_name in member_names
        if _forbidden_member_reason(member_name) is not None
    }
    assert not any(
        PurePosixPath(member_name).name.startswith(".env") for member_name in member_names
    )


def _assert_sdist_distribution_contract(member_names: set[str]) -> None:
    """Breaks if source packaging omits exact runtime paths or leaks local inputs."""
    assert _REQUIRED_RUNTIME_SOURCE_MEMBERS <= member_names
    assert not {
        member_name: _forbidden_member_reason(member_name)
        for member_name in member_names
        if _forbidden_member_reason(member_name) is not None
    }
    assert _ALLOWED_RELEASE_MANIFEST in member_names
    env_members = {
        member_name
        for member_name in member_names
        if PurePosixPath(member_name).name.startswith(".env")
    }
    assert env_members == {".env.example"}


def test_fresh_wheel_and_sdist_preserve_exact_graph_asset_bytes(tmp_path: Path) -> None:
    """Breaks if either distribution omits or mutates reviewed runtime evidence."""
    root = Path(__file__).resolve().parents[1]
    source_esm_path = root / "src" / _ESM_PACKAGE_PATH
    source_license_path = root / "src" / _LICENSE_PACKAGE_PATH
    source_authority_path = root / "src" / _AUTHORITY_PACKAGE_PATH
    source_package_path = root / "package.json"
    source_lock_path = root / "package-lock.json"
    source_vendor_script_path = root / "scripts" / "vendor-cytoscape.mjs"
    source_env_example_path = root / ".env.example"
    assert source_esm_path.is_file(), f"missing reviewed asset: {source_esm_path}"
    assert source_license_path.is_file(), f"missing reviewed license: {source_license_path}"
    assert source_authority_path.is_file(), f"missing reviewed authority: {source_authority_path}"
    source_esm = source_esm_path.read_bytes()
    source_license = source_license_path.read_bytes()
    source_authority = source_authority_path.read_bytes()
    source_package = source_package_path.read_bytes()
    source_lock = source_lock_path.read_bytes()
    source_vendor_script = source_vendor_script_path.read_bytes()
    source_env_example = source_env_example_path.read_bytes()
    expected_authority = _expected_authority(source_esm)
    assert len(source_esm) == _EXPECTED_ESM_SIZE
    assert json.loads(source_authority) == expected_authority
    assert (
        source_authority
        == (
            json.dumps(expected_authority, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode()
    )

    real_distribution_dir = tmp_path / "real-distribution"
    result = subprocess.run(
        ["uv", "build", "--out-dir", str(real_distribution_dir)],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_BUILD_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = list(real_distribution_dir.glob("*.whl"))
    sdists = list(real_distribution_dir.glob("*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1

    with zipfile.ZipFile(wheels[0]) as wheel:
        _assert_wheel_distribution_contract(set(wheel.namelist()))
        assert wheel.read(_ESM_PACKAGE_PATH) == source_esm
        assert wheel.read(_LICENSE_PACKAGE_PATH) == source_license
        wheel_authority = wheel.read(_AUTHORITY_PACKAGE_PATH)
    assert wheel_authority == source_authority
    assert hashlib.sha256(source_esm).hexdigest() == expected_authority["sha256"]

    with tarfile.open(sdists[0], mode="r:gz") as sdist:
        names = sdist.getnames()
        prefixes = {name.split("/", 1)[0] for name in names if "/" in name}
        assert len(prefixes) == 1
        prefix = prefixes.pop()
        sdist_members = {name.removeprefix(f"{prefix}/") for name in names}
        _assert_sdist_distribution_contract(sdist_members)
        assert _tar_bytes(sdist, f"{prefix}/src/{_ESM_PACKAGE_PATH}") == source_esm
        assert _tar_bytes(sdist, f"{prefix}/src/{_LICENSE_PACKAGE_PATH}") == source_license
        assert _tar_bytes(sdist, f"{prefix}/src/{_AUTHORITY_PACKAGE_PATH}") == source_authority
        assert _tar_bytes(sdist, f"{prefix}/package.json") == source_package
        assert _tar_bytes(sdist, f"{prefix}/package-lock.json") == source_lock
        assert _tar_bytes(sdist, f"{prefix}/scripts/vendor-cytoscape.mjs") == source_vendor_script
        assert _tar_bytes(sdist, f"{prefix}/.env.example") == source_env_example
        extracted_root = tmp_path / "sdist-source"
        sdist.extractall(extracted_root, filter="data")

    rebuilt_dir = tmp_path / "rebuilt-wheel"
    rebuilt = subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            str(rebuilt_dir),
            str(extracted_root / prefix),
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_BUILD_TIMEOUT_SECONDS,
    )
    assert rebuilt.returncode == 0, rebuilt.stdout + rebuilt.stderr
    rebuilt_wheels = list(rebuilt_dir.glob("*.whl"))
    assert len(rebuilt_wheels) == 1
    with zipfile.ZipFile(rebuilt_wheels[0]) as rebuilt_wheel:
        _assert_wheel_distribution_contract(set(rebuilt_wheel.namelist()))
        assert rebuilt_wheel.read(_ESM_PACKAGE_PATH) == source_esm
        assert rebuilt_wheel.read(_LICENSE_PACKAGE_PATH) == source_license
        assert rebuilt_wheel.read(_AUTHORITY_PACKAGE_PATH) == source_authority

    canary_source_root = _tracked_source_with_packaging_canaries(root, tmp_path)
    canary_distribution_dir = tmp_path / "canary-distribution"
    canary_result = subprocess.run(
        ["uv", "build", "--out-dir", str(canary_distribution_dir)],
        cwd=canary_source_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_BUILD_TIMEOUT_SECONDS,
    )
    assert canary_result.returncode == 0, canary_result.stdout + canary_result.stderr
    canary_wheels = list(canary_distribution_dir.glob("*.whl"))
    canary_sdists = list(canary_distribution_dir.glob("*.tar.gz"))
    assert len(canary_wheels) == 1
    assert len(canary_sdists) == 1
    with zipfile.ZipFile(canary_wheels[0]) as canary_wheel:
        _assert_wheel_distribution_contract(set(canary_wheel.namelist()))
    with tarfile.open(canary_sdists[0], mode="r:gz") as canary_sdist:
        canary_names = canary_sdist.getnames()
        canary_prefixes = {name.split("/", 1)[0] for name in canary_names if "/" in name}
        assert len(canary_prefixes) == 1
        canary_prefix = canary_prefixes.pop()
        canary_members = {
            name.removeprefix(f"{canary_prefix}/")
            for name in canary_names
            if name.startswith(f"{canary_prefix}/")
        }
        _assert_sdist_distribution_contract(canary_members)
        assert _tar_bytes(canary_sdist, f"{canary_prefix}/.env.example") == source_env_example
