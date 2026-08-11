"""Explicitly local, deterministic, non-authoritative Graph Atlas fixture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from .kg_grounding import GraphEdgeEvidence, GraphExplanation
from .kg_query import GraphQueryNotFoundError
from .kg_runtime import GraphRuntimeBinding, load_packaged_graph_binding
from .rag_payload import rag_movie_payload_sha256

_MOVIE_1 = "movie:1978_ZQ_001"
_MOVIE_2 = "movie:1982_ZJPD_001"
_MOVIE_UNAVAILABLE = "movie:offline_unavailable"
_PERSON = f"person-name:{'1' * 64}"
_GENRE = "genre:%E5%8B%95%E4%BD%9C"
_DIRECTOR_EDGE = "2" * 64
_WRITER_EDGE = "3" * 64
_CAST_EDGE = "4" * 64
_GENRE_EDGE = "5" * 64


@dataclass(frozen=True, slots=True)
class _Result:
    payload: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return self.payload


def _binding_fields(binding: GraphRuntimeBinding) -> dict[str, str]:
    return {
        "projection_id": binding.projection_id,
        "projection_digest": binding.projection_digest,
        "rag_release_id": binding.rag_release_id,
    }


def _movie_payload(movie_id: str, chinese_title: str, english_title: str) -> dict[str, str]:
    return {
        "record_kind": "movie",
        "movie_id": movie_id,
        "chinese_title": chinese_title,
        "english_title": english_title,
        "release_date": "1978-10-05" if movie_id == "1978_ZQ_001" else "1982-01-21",
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "袁和平",
        "cast": "成龍、袁小田",
        "genre": "動作、喜劇",
        "runtime_minutes": "111",
        "production_company": "離線示範資料",
        "data_source": "explicit non-authoritative offline fixture",
    }


class _OfflineGraphService:
    def __init__(self, binding: GraphRuntimeBinding) -> None:
        self._binding = binding

    def _entity(self, entity_id: str) -> dict[str, object]:
        fields = _binding_fields(self._binding)
        if entity_id == _MOVIE_1:
            bare, label, english, poster = "1978_ZQ_001", "醉拳", "Drunken Master", True
        elif entity_id == _MOVIE_2:
            bare, label, english, poster = (
                "1982_ZJPD_001",
                "醉拳（續作）",
                "Drunken Master II",
                True,
            )
        elif entity_id == _MOVIE_UNAVAILABLE:
            bare, label, english, poster = (
                "offline_unavailable",
                "海報不可用示範",
                "Unavailable Poster Fixture",
                False,
            )
        elif entity_id == _PERSON:
            return {
                **fields,
                "entity_id": entity_id,
                "entity_type": "person",
                "canonical_label": "袁和平",
                "identity_status": "name_only",
                "identity_caveat": (
                    "Matched by exact governed credit name within this Release; "
                    "same-name people may be combined."
                ),
                "movie_payload_sha256": None,
                "evidence_set_sha256": "b" * 64,
                "aliases": [],
                "movie_payload": None,
                "poster_url": None,
            }
        elif entity_id == _GENRE:
            return {
                **fields,
                "entity_id": entity_id,
                "entity_type": "genre",
                "canonical_label": "動作",
                "identity_status": "authoritative",
                "identity_caveat": None,
                "movie_payload_sha256": None,
                "evidence_set_sha256": "c" * 64,
                "aliases": [],
                "movie_payload": None,
                "poster_url": None,
            }
        else:
            raise GraphQueryNotFoundError("offline entity is unavailable")
        movie_payload = _movie_payload(bare, label, english)
        return {
            **fields,
            "entity_id": entity_id,
            "entity_type": "movie",
            "canonical_label": label,
            "identity_status": "authoritative",
            "identity_caveat": None,
            "movie_payload_sha256": rag_movie_payload_sha256(movie_payload),
            "evidence_set_sha256": None,
            "aliases": [],
            "movie_payload": movie_payload,
            "poster_url": f"/api/posters/{bare}" if poster else None,
        }

    def _edge(
        self,
        edge_id: str,
        predicate: str,
        subject: str,
        object_: str,
        source_movie_id: str,
        source_field: str,
    ) -> dict[str, object]:
        return {
            **_binding_fields(self._binding),
            "edge_id": edge_id,
            "predicate": predicate,
            "subject_entity_id": subject,
            "object_entity_id": object_,
            "source_movie_id": source_movie_id,
            "source_field": source_field,
            "source_value_sha256": "d" * 64,
            "occurrence_count": 1,
            "edge_payload_sha256": "e" * 64,
        }

    def search(self, request: Any) -> _Result:
        if request.query in {
            "海報不可用示範",
            _MOVIE_UNAVAILABLE,
            "Unavailable Poster Fixture",
        }:
            entity_ids = [_MOVIE_UNAVAILABLE]
        elif "袁和平" in request.query:
            entity_ids = [_PERSON]
        elif "動作" in request.query:
            entity_ids = [_GENRE]
        else:
            entity_ids = [_MOVIE_1, _MOVIE_2]
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if request.entity_types is not None:
            entities = [
                entity for entity in entities if entity["entity_type"] in request.entity_types
            ]
        all_items = [
            {
                "entity": entity,
                "match_kind": "exact_source_label",
                "matched_aliases": [],
                "simplified_collision": len(entities) > 1,
            }
            for entity in entities
        ]
        start = 1 if request.cursor == "offline-search-page-2" else 0
        items = all_items[start : start + request.limit]
        has_more = start + len(items) < len(all_items)
        return _Result(
            {
                **_binding_fields(self._binding),
                "items": items,
                "next_cursor": "offline-search-page-2" if has_more else None,
                "has_more": has_more,
            }
        )

    def entity(self, entity_id: str) -> _Result:
        return _Result({**_binding_fields(self._binding), "entity": self._entity(entity_id)})

    def neighborhood(self, request: Any) -> _Result:
        director = self._edge(
            _DIRECTOR_EDGE,
            "DIRECTED_BY",
            _MOVIE_1,
            _PERSON,
            "1978_ZQ_001",
            "director",
        )
        writer = self._edge(
            _WRITER_EDGE,
            "WRITTEN_BY",
            _MOVIE_1,
            _PERSON,
            "1978_ZQ_001",
            "screenwriter",
        )
        cast = self._edge(
            _CAST_EDGE,
            "ACTED_IN",
            _PERSON,
            _MOVIE_2,
            "1982_ZJPD_001",
            "cast",
        )
        genre = self._edge(
            _GENRE_EDGE,
            "HAS_GENRE",
            _MOVIE_2,
            _GENRE,
            "1982_ZJPD_001",
            "genre",
        )
        groups: list[dict[str, Any]]
        if request.expanded_entity_id == _MOVIE_1:
            groups = [{"entity": self._entity(_PERSON), "edges": [director, writer]}]
        elif request.expanded_entity_id == _PERSON:
            groups = [
                {"entity": self._entity(_MOVIE_1), "edges": [director, writer]},
                {"entity": self._entity(_MOVIE_2), "edges": [cast]},
            ]
        elif request.expanded_entity_id == _MOVIE_2:
            groups = [
                {"entity": self._entity(_PERSON), "edges": [cast]},
                {"entity": self._entity(_GENRE), "edges": [genre]},
            ]
        elif request.expanded_entity_id == _GENRE:
            groups = [{"entity": self._entity(_MOVIE_2), "edges": [genre]}]
        else:
            groups = []
        groups = [
            {
                "entity": group["entity"],
                "edges": [
                    edge for edge in group["edges"] if edge["predicate"] in request.predicates
                ],
            }
            for group in groups
        ]
        groups = [group for group in groups if group["edges"]]
        start = 1 if request.cursor == "offline-neighborhood-page-2" else 0
        page = groups[start : start + request.page_size]
        has_more = start + len(page) < len(groups)
        return _Result(
            {
                **_binding_fields(self._binding),
                "origin_entity_id": request.origin_entity_id,
                "expanded_entity_id": request.expanded_entity_id,
                "groups": page,
                "next_cursor": "offline-neighborhood-page-2" if has_more else None,
                "has_more": has_more,
            }
        )

    def paths(self, request: Any) -> _Result:
        path = {
            "entities": [
                self._entity(_MOVIE_1),
                self._entity(_PERSON),
                self._entity(_MOVIE_2),
                self._entity(_GENRE),
            ],
            "edges": [
                self._edge(
                    _DIRECTOR_EDGE,
                    "DIRECTED_BY",
                    _MOVIE_1,
                    _PERSON,
                    "1978_ZQ_001",
                    "director",
                ),
                self._edge(
                    _CAST_EDGE,
                    "ACTED_IN",
                    _PERSON,
                    _MOVIE_2,
                    "1982_ZJPD_001",
                    "cast",
                ),
                self._edge(
                    _GENRE_EDGE,
                    "HAS_GENRE",
                    _MOVIE_2,
                    _GENRE,
                    "1982_ZJPD_001",
                    "genre",
                ),
            ],
        }
        alternate_path = {
            "entities": path["entities"],
            "edges": [
                self._edge(
                    _WRITER_EDGE,
                    "WRITTEN_BY",
                    _MOVIE_1,
                    _PERSON,
                    "1978_ZQ_001",
                    "screenwriter",
                ),
                *path["edges"][1:],
            ],
        }
        paths = (
            [path, alternate_path]
            if request.max_depth >= 3
            and (request.source_entity_id, request.target_entity_id) == (_MOVIE_1, _GENRE)
            else []
        )
        return _Result(
            {
                **_binding_fields(self._binding),
                "source_entity_id": request.source_entity_id,
                "target_entity_id": request.target_entity_id,
                "paths": paths[: request.max_paths],
                "incomplete": False,
            }
        )

    def recommendations(self, request: Any) -> _Result:
        items = (
            []
            if _MOVIE_2 in request.excluded_movie_entity_ids
            else [
                {
                    "entity": self._entity(_MOVIE_2),
                    "graph_score": 5,
                    "reasons": [
                        {
                            "component": "shared_director",
                            "contributors": [
                                {
                                    "entity": self._entity(_PERSON),
                                    "anchor_edge_id": _DIRECTOR_EDGE,
                                    "candidate_edge_id": "6" * 64,
                                }
                            ],
                            "additional_shared_count": 0,
                        }
                    ],
                    "semantic_distance": 0.25 if request.preference else None,
                }
            ]
        )
        return _Result(
            {
                **_binding_fields(self._binding),
                "anchor_entity_id": request.anchor_entity_id,
                "items": items[: request.limit],
            }
        )

    def explain(
        self,
        question: str,
        path_entity_ids: tuple[str, ...],
        path_edge_ids: tuple[str, ...],
    ) -> GraphExplanation:
        del question
        edge_specs = {
            _DIRECTOR_EDGE: (
                "DIRECTED_BY",
                _MOVIE_1,
                "醉拳",
                _PERSON,
                "袁和平",
                "1978_ZQ_001",
                "director",
            ),
            _WRITER_EDGE: (
                "WRITTEN_BY",
                _MOVIE_1,
                "醉拳",
                _PERSON,
                "袁和平",
                "1978_ZQ_001",
                "screenwriter",
            ),
            _CAST_EDGE: (
                "ACTED_IN",
                _PERSON,
                "袁和平",
                _MOVIE_2,
                "醉拳（續作）",
                "1982_ZJPD_001",
                "cast",
            ),
            _GENRE_EDGE: (
                "HAS_GENRE",
                _MOVIE_2,
                "醉拳（續作）",
                _GENRE,
                "動作",
                "1982_ZJPD_001",
                "genre",
            ),
        }
        graph_citations = tuple(
            GraphEdgeEvidence(
                evidence_id=f"graph:{edge_id}",
                edge_id=edge_id,
                predicate=cast(Any, edge_specs[edge_id][0]),
                subject_entity_id=edge_specs[edge_id][1],
                subject_label=edge_specs[edge_id][2],
                object_entity_id=edge_specs[edge_id][3],
                object_label=edge_specs[edge_id][4],
                source_movie_id=edge_specs[edge_id][5],
                source_field=cast(Any, edge_specs[edge_id][6]),
                source_value_sha256="d" * 64,
            )
            for edge_id in path_edge_ids
        )
        citation_ids = tuple(item.evidence_id for item in graph_citations)
        markers = "".join(f"[{citation_id}]" for citation_id in citation_ids)
        return GraphExplanation(
            answer_markdown=f"這是明確標示為非權威的離線示範關係路徑。{markers}",
            citation_ids=citation_ids,
            citations=graph_citations,
            path_entity_ids=path_entity_ids,
            path_edge_ids=path_edge_ids,
        )


def create_offline_graph_fixture(
    expected_projection_digest: str,
) -> tuple[GraphRuntimeBinding, _OfflineGraphService]:
    """Bind the explicit fixture to the same validated packaged runtime identity."""
    binding = load_packaged_graph_binding()
    if binding.projection_digest != expected_projection_digest:
        from .demo_api import DemoConfigurationError

        raise DemoConfigurationError("graph configuration is invalid")
    return binding, _OfflineGraphService(binding)
