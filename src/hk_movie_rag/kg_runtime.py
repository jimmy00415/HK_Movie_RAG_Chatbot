"""Import-safe packaged runtime authority for the first Graph Atlas projection."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any, cast

from .kg_canonical import canonical_json_bytes, sha256_hex

_PROJECTION_ID = "v1.2-kg1"
_RAG_RELEASE_ID = "v1.2-demo"
_PROJECTION_DIGEST = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
_MANIFEST_FILE_SHA256 = "33a76cf20bea22eb3b39a6752c3515ce2a31015a183d55c4469e2c1e366ff1e4"
_GRAPH_ASSET_SHA256 = "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_ARTIFACTS = ("kg_aliases.jsonl", "kg_edges.jsonl", "kg_entities.jsonl")
_ASSET_AUTHORITY: Mapping[str, object] = {
    "license": "MIT",
    "npm_integrity": (
        "sha512-62rNSrioXw93uliKFBwjukeQyeWwH2PqDrTac31r2P6464u3AUvTk0xS4LVvT251"
        "g7IgkFunrI48ZEZGjywSOg=="
    ),
    "npm_package": "cytoscape",
    "npm_shasum": "5fbe2eb1cf76b070a8ecd5647c35f65aa097c9c6",
    "path": "/static/cytoscape-3.34.0.esm.min.mjs",
    "sha256": _GRAPH_ASSET_SHA256,
    "size": 433_927,
    "source_path": "src/hk_movie_rag/static/cytoscape-3.34.0.esm.min.mjs",
    "version": "3.34.0",
}


@dataclass(frozen=True, slots=True)
class GraphRuntimeBinding:
    """Exact immutable package/runtime identity exposed to graph consumers."""

    projection_id: str
    rag_release_id: str
    projection_digest: str
    manifest_file_sha256: str
    graph_asset_sha256: str

    def as_graph_binding(self) -> Any:
        """Convert by semantic keywords because ``GraphBinding`` has a different field order."""
        from .kg_db import GraphBinding

        return GraphBinding(
            projection_id=self.projection_id,
            projection_digest=self.projection_digest,
            rag_release_id=self.rag_release_id,
        )


def load_packaged_graph_binding() -> GraphRuntimeBinding:
    """Load and independently prove both packaged graph authorities and exact ESM bytes."""
    try:
        from jsonschema import Draft202012Validator

        manifest_bytes = (
            resources.files("hk_movie_rag.authorities")
            .joinpath("kg_projection_v1_2_kg1.json")
            .read_bytes()
        )
        manifest = _canonical_object(manifest_bytes)
        schema_bytes = (
            resources.files("hk_movie_rag.schemas")
            .joinpath("kg_projection_manifest.schema.json")
            .read_bytes()
        )
        schema = _json_object(schema_bytes)
        Draft202012Validator(schema).validate(manifest)
        _validate_manifest(manifest, manifest_bytes)

        asset_authority_bytes = (
            resources.files("hk_movie_rag.authorities")
            .joinpath("graph_atlas_assets_v1.json")
            .read_bytes()
        )
        asset_authority = _canonical_object(asset_authority_bytes)
        if asset_authority != _ASSET_AUTHORITY:
            raise ValueError("asset authority mismatch")
        esm = (
            resources.files("hk_movie_rag.static")
            .joinpath("cytoscape-3.34.0.esm.min.mjs")
            .read_bytes()
        )
        if len(esm) != _ASSET_AUTHORITY["size"] or _sha256(esm) != _GRAPH_ASSET_SHA256:
            raise ValueError("asset bytes mismatch")
    except Exception:  # noqa: BLE001 - collapse every authority/resource failure
        _raise_invalid()

    return GraphRuntimeBinding(
        projection_id=_PROJECTION_ID,
        rag_release_id=_RAG_RELEASE_ID,
        projection_digest=_PROJECTION_DIGEST,
        manifest_file_sha256=_sha256(manifest_bytes),
        graph_asset_sha256=_sha256(esm),
    )


def _raise_invalid() -> None:
    from .demo_api import DemoConfigurationError

    raise DemoConfigurationError("graph configuration is invalid") from None


def _duplicate_safe_object(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    raise ValueError("non-finite JSON constant")


def _json_object(content: bytes) -> dict[str, object]:
    if content.startswith(b"\xef\xbb\xbf"):
        raise ValueError("UTF-8 BOM")
    text = content.decode("utf-8", errors="strict")
    value = json.loads(
        text,
        object_pairs_hook=_duplicate_safe_object,
        parse_constant=_reject_constant,
    )
    if not isinstance(value, dict):
        raise TypeError("JSON object required")
    return cast(dict[str, object], value)


def _canonical_object(content: bytes) -> dict[str, object]:
    value = _json_object(content)
    if content != canonical_json_bytes(value) + b"\n":
        raise ValueError("canonical JSON required")
    return value


def _validate_manifest(manifest: Mapping[str, object], manifest_bytes: bytes) -> None:
    if (
        manifest.get("projection_id") != _PROJECTION_ID
        or manifest.get("rag_release_id") != _RAG_RELEASE_ID
        or manifest.get("projection_digest") != _PROJECTION_DIGEST
        or _sha256(manifest_bytes) != _MANIFEST_FILE_SHA256
    ):
        raise ValueError("frozen projection identity mismatch")
    projection_digest = manifest.get("projection_digest")
    if type(projection_digest) is not str or _SHA256.fullmatch(projection_digest) is None:
        raise ValueError("projection digest invalid")
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    if (
        sha256_hex("hk-movie-kg/projection/v1", canonical_json_bytes(digest_input))
        != projection_digest
    ):
        raise ValueError("projection aggregate mismatch")
    counts = _mapping(manifest.get("expected_counts"))
    aliases = _exact_counts(counts.get("aliases"), ("genre", "movie", "person", "total"))
    edges = _exact_counts(
        counts.get("edges"),
        ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY", "total"),
    )
    entities = _exact_counts(counts.get("entities"), ("genre", "movie", "person", "total"))
    if (
        aliases["genre"] + aliases["movie"] + aliases["person"] != aliases["total"]
        or edges["ACTED_IN"] + edges["DIRECTED_BY"] + edges["HAS_GENRE"] + edges["WRITTEN_BY"]
        != edges["total"]
        or entities["genre"] + entities["movie"] + entities["person"] != entities["total"]
    ):
        raise ValueError("count aggregate mismatch")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 3:
        raise ValueError("artifact authority invalid")
    expected_rows = (aliases["total"], edges["total"], entities["total"])
    for item, name, expected_row_count in zip(artifacts, _ARTIFACTS, expected_rows, strict=True):
        authority = _mapping(item)
        if set(authority) != {"path", "row_count", "sha256", "size_bytes"}:
            raise ValueError("artifact authority keys invalid")
        if (
            authority.get("path") != name
            or type(authority.get("row_count")) is not int
            or authority["row_count"] != expected_row_count
            or type(authority.get("size_bytes")) is not int
            or cast(int, authority["size_bytes"]) < 1
            or type(authority.get("sha256")) is not str
            or _SHA256.fullmatch(cast(str, authority["sha256"])) is None
        ):
            raise ValueError("artifact authority invalid")


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("mapping required")
    return value


def _exact_counts(value: object, keys: tuple[str, ...]) -> dict[str, int]:
    mapping = _mapping(value)
    if set(mapping) != set(keys):
        raise ValueError("count keys invalid")
    result: dict[str, int] = {}
    for key in keys:
        item = mapping[key]
        if type(item) is not int or item < 0:
            raise ValueError("count invalid")
        result[key] = item
    return result


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
