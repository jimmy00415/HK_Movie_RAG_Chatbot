"""Built-package parity contracts for the local Graph Atlas runtime."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tarfile
import zipfile
from pathlib import Path

_ESM_PACKAGE_PATH = "hk_movie_rag/static/cytoscape-3.34.0.esm.min.mjs"
_LICENSE_PACKAGE_PATH = "hk_movie_rag/static/cytoscape-3.34.0.LICENSE.txt"
_AUTHORITY_PACKAGE_PATH = "hk_movie_rag/authorities/graph_atlas_assets_v1.json"
_EXPECTED_ESM_SIZE = 433_927
_EXPECTED_INTEGRITY = "sha512-62rNSrioXw93uliKFBwjukeQyeWwH2PqDrTac31r2P6464u3AUvTk0xS4LVvT251g7IgkFunrI48ZEZGjywSOg=="
_EXPECTED_SHASUM = "5fbe2eb1cf76b070a8ecd5647c35f65aa097c9c6"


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


def test_fresh_wheel_and_sdist_preserve_exact_graph_asset_bytes(tmp_path: Path) -> None:
    """Breaks if either distribution omits or mutates reviewed runtime evidence."""
    root = Path(__file__).resolve().parents[1]
    source_esm_path = root / "src" / _ESM_PACKAGE_PATH
    source_license_path = root / "src" / _LICENSE_PACKAGE_PATH
    source_authority_path = root / "src" / _AUTHORITY_PACKAGE_PATH
    source_package_path = root / "package.json"
    source_lock_path = root / "package-lock.json"
    source_vendor_script_path = root / "scripts" / "vendor-cytoscape.mjs"
    assert source_esm_path.is_file(), f"missing reviewed asset: {source_esm_path}"
    assert source_license_path.is_file(), f"missing reviewed license: {source_license_path}"
    assert source_authority_path.is_file(), f"missing reviewed authority: {source_authority_path}"
    source_esm = source_esm_path.read_bytes()
    source_license = source_license_path.read_bytes()
    source_authority = source_authority_path.read_bytes()
    source_package = source_package_path.read_bytes()
    source_lock = source_lock_path.read_bytes()
    source_vendor_script = source_vendor_script_path.read_bytes()
    expected_authority = _expected_authority(source_esm)
    assert len(source_esm) == _EXPECTED_ESM_SIZE
    assert json.loads(source_authority) == expected_authority
    assert (
        source_authority
        == (
            json.dumps(expected_authority, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode()
    )

    result = subprocess.run(
        ["uv", "build", "--out-dir", str(tmp_path)],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = list(tmp_path.glob("*.whl"))
    sdists = list(tmp_path.glob("*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1

    with zipfile.ZipFile(wheels[0]) as wheel:
        assert all("node_modules" not in name.split("/") for name in wheel.namelist())
        assert wheel.read(_ESM_PACKAGE_PATH) == source_esm
        assert wheel.read(_LICENSE_PACKAGE_PATH) == source_license
        wheel_authority = wheel.read(_AUTHORITY_PACKAGE_PATH)
    assert wheel_authority == source_authority
    assert hashlib.sha256(source_esm).hexdigest() == expected_authority["sha256"]

    with tarfile.open(sdists[0], mode="r:gz") as sdist:
        names = sdist.getnames()
        assert all("node_modules" not in name.split("/") for name in names)
        prefixes = {name.split("/", 1)[0] for name in names if "/" in name}
        assert len(prefixes) == 1
        prefix = prefixes.pop()
        assert _tar_bytes(sdist, f"{prefix}/src/{_ESM_PACKAGE_PATH}") == source_esm
        assert _tar_bytes(sdist, f"{prefix}/src/{_LICENSE_PACKAGE_PATH}") == source_license
        assert _tar_bytes(sdist, f"{prefix}/src/{_AUTHORITY_PACKAGE_PATH}") == source_authority
        assert _tar_bytes(sdist, f"{prefix}/package.json") == source_package
        assert _tar_bytes(sdist, f"{prefix}/package-lock.json") == source_lock
        assert _tar_bytes(sdist, f"{prefix}/scripts/vendor-cytoscape.mjs") == source_vendor_script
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
        timeout=120,
    )
    assert rebuilt.returncode == 0, rebuilt.stdout + rebuilt.stderr
    rebuilt_wheels = list(rebuilt_dir.glob("*.whl"))
    assert len(rebuilt_wheels) == 1
    with zipfile.ZipFile(rebuilt_wheels[0]) as rebuilt_wheel:
        assert all("node_modules" not in name.split("/") for name in rebuilt_wheel.namelist())
        assert rebuilt_wheel.read(_ESM_PACKAGE_PATH) == source_esm
        assert rebuilt_wheel.read(_LICENSE_PACKAGE_PATH) == source_license
        assert rebuilt_wheel.read(_AUTHORITY_PACKAGE_PATH) == source_authority
