"""Fail-closed runtime binding contracts for the packaged Graph Atlas authority."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from hk_movie_rag.demo_api import DemoConfigurationError, DemoSettings
from hk_movie_rag.kg_runtime import GraphRuntimeBinding, load_packaged_graph_binding
from hk_movie_rag.poster_authority import POSTER_SERVING_AUTHORITY_SHA256
from hk_movie_rag.relevance import GENERAL_RELEVANCE_POLICY_SHA256

PROJECTION_ID = "v1.2-kg1"
RAG_RELEASE_ID = "v1.2-demo"
PROJECTION_DIGEST = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
MANIFEST_FILE_SHA256 = "33a76cf20bea22eb3b39a6752c3515ce2a31015a183d55c4469e2c1e366ff1e4"
GRAPH_ASSET_SHA256 = "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051"


def valid_demo_env(**updates: str) -> dict[str, str]:
    values = {
        "GOOGLE_CLOUD_PROJECT": "motionexpaiweb",
        "VERTEX_LOCATION": "global",
        "RAG_RELEASE_ID": RAG_RELEASE_ID,
        "RAG_EMBEDDING_MODEL": "gemini-embedding-2",
        "RAG_EMBEDDING_DIMENSION": "768",
        "RAG_GENERATION_MODEL": "gemini-3.5-flash-lite",
        "RAG_RELEASE_BUCKET": "private-demo-bucket",
        "RAG_RELEVANCE_POLICY_SHA256": GENERAL_RELEVANCE_POLICY_SHA256,
        "RAG_POSTER_AUTHORITY_SHA256": POSTER_SERVING_AUTHORITY_SHA256,
        "K_REVISION": "hk-movie-rag-demo-00010-abc",
        "RAG_IMAGE_DIGEST": f"sha256:{'1' * 64}",
        "RAG_DEMO_ACCESS_KEY": "correct-demo-code",
    }
    values.update(updates)
    return values


@pytest.mark.parametrize("value", ["1", "TRUE", "yes", "False ", "", " true"])
def test_graph_flag_rejects_every_non_literal_boolean(value: str) -> None:
    """Breaks if a deployment can accidentally enable/disable graph through coercion."""
    with pytest.raises(DemoConfigurationError, match="graph configuration"):
        DemoSettings.from_env(valid_demo_env(RAG_GRAPH_ENABLED=value))


def test_graph_flag_defaults_false_only_when_absent() -> None:
    settings = DemoSettings.from_env(valid_demo_env())

    assert settings.graph_enabled is False
    assert settings.graph_projection_sha256 is None


def test_disabled_graph_needs_no_projection_digest_and_discards_one() -> None:
    settings = DemoSettings.from_env(
        valid_demo_env(
            RAG_GRAPH_ENABLED="false",
            RAG_GRAPH_PROJECTION_SHA256="not-authority-when-disabled",
        )
    )

    assert settings.graph_enabled is False
    assert settings.graph_projection_sha256 is None


@pytest.mark.parametrize(
    "configured",
    [None, "", "0" * 63, "A" * 64, "g" * 64, f"{'0' * 64} "],
)
def test_enabled_graph_requires_exact_lowercase_projection_digest_syntax(
    configured: str | None,
) -> None:
    values = valid_demo_env(RAG_GRAPH_ENABLED="true")
    if configured is not None:
        values["RAG_GRAPH_PROJECTION_SHA256"] = configured

    with pytest.raises(DemoConfigurationError, match="graph configuration"):
        DemoSettings.from_env(values)


def test_projection_id_is_not_an_environment_setting() -> None:
    values = valid_demo_env(
        RAG_GRAPH_ENABLED="true",
        RAG_GRAPH_PROJECTION_SHA256=PROJECTION_DIGEST,
        RAG_GRAPH_PROJECTION_ID="attacker-selected-projection",
    )

    settings = DemoSettings.from_env(values)

    assert not hasattr(settings, "graph_projection_id")
    assert settings.graph_projection_sha256 == PROJECTION_DIGEST


def test_packaged_graph_binding_is_exact_frozen_authority() -> None:
    binding = load_packaged_graph_binding()

    assert binding == GraphRuntimeBinding(
        projection_id=PROJECTION_ID,
        rag_release_id=RAG_RELEASE_ID,
        projection_digest=PROJECTION_DIGEST,
        manifest_file_sha256=MANIFEST_FILE_SHA256,
        graph_asset_sha256=GRAPH_ASSET_SHA256,
    )
    with pytest.raises(FrozenInstanceError):
        binding.projection_id = "other"  # type: ignore[misc]
    assert set(GraphRuntimeBinding.__slots__) == {
        "projection_id",
        "rag_release_id",
        "projection_digest",
        "manifest_file_sha256",
        "graph_asset_sha256",
    }


def _copy_runtime_resources(tmp_path: Path) -> dict[str, Path]:
    root = Path(__file__).resolve().parents[1] / "src" / "hk_movie_rag"
    package_root = tmp_path / "hk_movie_rag"
    for relative in (
        "authorities/kg_projection_v1_2_kg1.json",
        "authorities/graph_atlas_assets_v1.json",
        "schemas/kg_projection_manifest.schema.json",
        "static/cytoscape-3.34.0.esm.min.mjs",
    ):
        destination = package_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, destination)
    return {
        "hk_movie_rag": package_root,
        "hk_movie_rag.authorities": package_root / "authorities",
        "hk_movie_rag.schemas": package_root / "schemas",
        "hk_movie_rag.static": package_root / "static",
    }


def _patch_resources(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, Path]:
    from hk_movie_rag import kg_runtime

    roots = _copy_runtime_resources(tmp_path)
    monkeypatch.setattr(kg_runtime.resources, "files", lambda package: roots[package])
    return roots


def _manifest_bytes(roots: dict[str, Path]) -> bytes:
    return (roots["hk_movie_rag.authorities"] / "kg_projection_v1_2_kg1.json").read_bytes()


def _write_manifest(roots: dict[str, Path], content: bytes) -> None:
    (roots["hk_movie_rag.authorities"] / "kg_projection_v1_2_kg1.json").write_bytes(content)


def _canonical(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )


def _rebind_projection_digest(value: dict[str, object]) -> None:
    digest_input = {key: item for key, item in value.items() if key != "projection_digest"}
    payload = _canonical(digest_input).rstrip(b"\n")
    value["projection_digest"] = hashlib.sha256(
        b"hk-movie-kg/projection/v1\0" + payload
    ).hexdigest()


def _mutate_mapping(
    roots: dict[str, Path],
    mutate: Callable[[dict[str, object]], None],
) -> None:
    value = json.loads(_manifest_bytes(roots))
    mutate(value)
    _write_manifest(roots, _canonical(value))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.pop("schema_version"),
        lambda value: value.__setitem__("extra", "forbidden"),
        lambda value: value.__setitem__("projection_id", "v1.2-kg2"),
        lambda value: value.__setitem__("rag_release_id", "v1.3-demo"),
        lambda value: value.__setitem__("projection_digest", "0" * 64),
        lambda value: value.__setitem__("projection_digest", "A" * 64),
        lambda value: value.__setitem__("schema_version", 1),
        lambda value: value.__setitem__("expected_counts", []),
        lambda value: value["expected_counts"]["entities"].__setitem__("total", 1),  # type: ignore[index,union-attr]
        lambda value: value["artifacts"][0].__setitem__("row_count", True),  # type: ignore[index,union-attr]
        lambda value: value["artifacts"][0].__setitem__("path", "../kg_aliases.jsonl"),  # type: ignore[index,union-attr]
    ],
)
def test_packaged_projection_authority_rejects_schema_aggregate_and_identity_tamper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutation: Callable[[dict[str, object]], None],
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    _mutate_mapping(roots, mutation)

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value["expected_counts"]["entities"].__setitem__("total", 10_731),  # type: ignore[index,union-attr]
        lambda value: value["artifacts"][0].__setitem__("row_count", 14_601),  # type: ignore[index,union-attr]
        lambda value: value["artifacts"][0].pop("sha256"),  # type: ignore[index,union-attr]
        lambda value: value["expected_counts"]["edges"].__setitem__("extra", 1),  # type: ignore[index,union-attr]
    ],
)
def test_schema_and_count_aggregates_fail_even_with_a_recomputed_projection_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutation: Callable[[dict[str, object]], None],
) -> None:
    from hk_movie_rag import kg_runtime

    roots = _patch_resources(monkeypatch, tmp_path)
    value = json.loads(_manifest_bytes(roots))
    mutation(value)
    _rebind_projection_digest(value)
    mutated = _canonical(value)
    _write_manifest(roots, mutated)
    monkeypatch.setattr(kg_runtime, "_MANIFEST_FILE_SHA256", hashlib.sha256(mutated).hexdigest())
    monkeypatch.setattr(kg_runtime, "_PROJECTION_DIGEST", value["projection_digest"])

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


@pytest.mark.parametrize(
    ("field", "value"),
    [("projection_id", "v1.2-kg2"), ("rag_release_id", "v1.3-demo")],
)
def test_frozen_projection_and_parent_release_reject_recomputed_valid_aggregate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    from hk_movie_rag import kg_runtime

    roots = _patch_resources(monkeypatch, tmp_path)
    manifest = json.loads(_manifest_bytes(roots))
    manifest[field] = value
    _rebind_projection_digest(manifest)
    mutated = _canonical(manifest)
    _write_manifest(roots, mutated)
    monkeypatch.setattr(kg_runtime, "_MANIFEST_FILE_SHA256", hashlib.sha256(mutated).hexdigest())
    monkeypatch.setattr(kg_runtime, "_PROJECTION_DIGEST", manifest["projection_digest"])

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


@pytest.mark.parametrize(
    "transform",
    [
        lambda raw: b"\xef\xbb\xbf" + raw,
        lambda raw: raw.replace(b"\n", b"\r\n"),
        lambda raw: b" " + raw,
        lambda raw: raw.rstrip(b"\n"),
        lambda raw: raw + b"\n",
        lambda raw: raw.replace(b'"artifacts":', b'"artifacts" :', 1),
        lambda raw: raw.replace(b'"artifacts":', b'"projection_id":"v1.2-kg1","artifacts":', 1),
        lambda raw: raw.replace(
            b'"entities":{"genre":33,',
            b'"entities":{"genre":33,"genre":33,',
            1,
        ),
        lambda raw: raw.replace(b'"schema_version":"1.0"', b'"schema_version":NaN', 1),
        lambda _raw: b"\xff",
    ],
)
def test_packaged_projection_authority_rejects_noncanonical_duplicate_and_nonfinite_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    transform: Callable[[bytes], bytes],
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    _write_manifest(roots, transform(_manifest_bytes(roots)))

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$") as raised:
        load_packaged_graph_binding()

    assert str(tmp_path) not in str(raised.value)


def test_projection_authority_rejects_unsorted_minified_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    value = json.loads(_manifest_bytes(roots))
    reversed_value = dict(reversed(tuple(value.items())))
    unsorted = (
        json.dumps(
            reversed_value,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    assert b" " not in unsorted
    _write_manifest(roots, unsorted)

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.pop("license"),
        lambda value: value.__setitem__("extra", "forbidden"),
        lambda value: value.__setitem__("license", "Apache-2.0"),
        lambda value: value.__setitem__("npm_package", "other"),
        lambda value: value.__setitem__("npm_integrity", "sha512-other"),
        lambda value: value.__setitem__("npm_shasum", "0" * 40),
        lambda value: value.__setitem__("version", "3.35.0"),
        lambda value: value.__setitem__("path", "https://cdn.invalid/cytoscape.mjs"),
        lambda value: value.__setitem__("source_path", "../cytoscape.mjs"),
        lambda value: value.__setitem__("size", True),
        lambda value: value.__setitem__("size", 433_928),
        lambda value: value.__setitem__("sha256", "0" * 64),
        lambda value: value.__setitem__("sha256", "A" * 64),
    ],
)
def test_graph_asset_authority_rejects_metadata_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutation: Callable[[dict[str, object]], None],
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    authority_path = roots["hk_movie_rag.authorities"] / "graph_atlas_assets_v1.json"
    value = json.loads(authority_path.read_bytes())
    mutation(value)
    authority_path.write_bytes(_canonical(value))

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


@pytest.mark.parametrize(
    "transform",
    [
        lambda raw: b"\xef\xbb\xbf" + raw,
        lambda raw: raw.replace(b"\n", b"\r\n"),
        lambda raw: raw.rstrip(b"\n"),
        lambda raw: raw + b"\n",
        lambda raw: raw.replace(b'"license":', b'"license" :', 1),
        lambda raw: raw.replace(b'"license":"MIT"', b'"license":"MIT","license":"MIT"'),
        lambda raw: raw.replace(b'"size":433927', b'"size":NaN'),
        lambda _raw: b"\xff",
    ],
)
def test_graph_asset_authority_requires_unique_canonical_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    transform: Callable[[bytes], bytes],
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    authority_path = roots["hk_movie_rag.authorities"] / "graph_atlas_assets_v1.json"
    authority_path.write_bytes(transform(authority_path.read_bytes()))

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


def test_graph_asset_binding_recomputes_actual_esm_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    roots = _patch_resources(monkeypatch, tmp_path)
    esm_path = roots["hk_movie_rag.static"] / "cytoscape-3.34.0.esm.min.mjs"
    esm_path.write_bytes(esm_path.read_bytes() + b"\n// tampered")

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$"):
        load_packaged_graph_binding()


def test_resource_failures_are_collapsed_without_path_or_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hk_movie_rag import kg_runtime

    secret = "C:/private/operator/token.json"

    def fail(_package: str) -> object:
        raise OSError(secret)

    monkeypatch.setattr(kg_runtime.resources, "files", fail)

    with pytest.raises(DemoConfigurationError, match="^graph configuration is invalid$") as raised:
        load_packaged_graph_binding()

    assert secret not in str(raised.value)


def test_importing_runtime_module_does_not_read_package_resources(tmp_path: Path) -> None:
    script = (
        "import importlib.resources; "
        "importlib.resources.files=lambda *_: (_ for _ in ()).throw(RuntimeError('READ')); "
        "import hk_movie_rag.kg_runtime; print('imported')"
    )
    executed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert executed.returncode == 0, executed.stdout + executed.stderr
    assert executed.stdout.strip() == "imported"


def test_env_example_pins_disabled_default_and_current_nonsecret_digest() -> None:
    env_example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")

    assert "RAG_GRAPH_ENABLED=false" in env_example
    assert f"RAG_GRAPH_PROJECTION_SHA256={PROJECTION_DIGEST}" in env_example
    assert "RAG_GRAPH_PROJECTION_ID" not in env_example


def test_fresh_extracted_wheel_executes_packaged_runtime_loader(tmp_path: Path) -> None:
    """Breaks if loader works only from a checkout or omits one packaged authority."""
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "dist"
    built = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(output)],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    wheels = list(output.glob("*.whl"))
    assert len(wheels) == 1
    extracted = tmp_path / "wheel-root"
    with zipfile.ZipFile(wheels[0]) as archive:
        archive.extractall(extracted)
    script = (
        "import json,sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "from hk_movie_rag.kg_runtime import load_packaged_graph_binding; "
        "b=load_packaged_graph_binding(); "
        "print(json.dumps([b.projection_id,b.rag_release_id,b.projection_digest,"
        "b.manifest_file_sha256,b.graph_asset_sha256]))"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    executed = subprocess.run(
        [sys.executable, "-c", script, str(extracted)],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert executed.returncode == 0, executed.stdout + executed.stderr
    assert json.loads(executed.stdout) == [
        PROJECTION_ID,
        RAG_RELEASE_ID,
        PROJECTION_DIGEST,
        MANIFEST_FILE_SHA256,
        GRAPH_ASSET_SHA256,
    ]
