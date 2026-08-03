"""Typed inputs and outputs for deterministic structured movie recommendations."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConversationExchange:
    question: str
    answer: str
    movie_ids: tuple[str, ...]


@dataclass(frozen=True)
class RecommendationPlan:
    requested_count: int
    genres: tuple[str, ...]
    tier: str | None
    year_from: int | None
    year_to: int | None
    diversify_decades: bool
    continuation: bool
    excluded_movie_ids: tuple[str, ...]
    context_text: str


@dataclass(frozen=True)
class RecommendationSearch:
    records: tuple[dict[str, object], ...]
    total_matches: int
