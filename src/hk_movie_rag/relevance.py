"""Immutable generic-search relevance policy and deterministic movie-domain signals."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from types import MappingProxyType
from typing import cast

from .retrieval import (
    has_controlled_movie_list_intent,
    has_explicit_recommendation_intent,
    normalize_query_text,
    unambiguous_movie_genres,
)

_POLICY_PACKAGE = "hk_movie_rag.policies"
_POLICY_RESOURCE = "general_relevance_policy.json"
_GOLDEN_RESOURCE = "general_relevance_golden.jsonl"
_POLICY_KEYS = frozenset(
    {
        "schema_version",
        "policy_id",
        "release_id",
        "embedding_model",
        "embedding_dimension",
        "distance_metric",
        "distance_cutoff",
        "golden_sha256",
    }
)
_EXPECTED_POLICY: Mapping[str, object] = MappingProxyType(
    {
        "schema_version": "1.0",
        "policy_id": "general-relevance/v1",
        "release_id": "v1.2-demo",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimension": 768,
        "distance_metric": "pgvector_cosine_distance",
        "distance_cutoff": 0.36,
        "golden_sha256": "f56b81c15d8876f1078356913740f6d028a7c13addd84252c01629301ae3c489",
    }
)

_EXPLICIT_MOVIE_TERMS = (
    "電影",
    "电影",
    "影片",
    "港片",
    "港產片",
    "港产片",
    "功夫片",
    "警匪片",
    "動作片",
    "动作片",
    "武俠片",
    "武侠片",
    "愛情片",
    "爱情片",
    "劇情片",
    "剧情片",
    "恐怖片",
    "喜劇片",
    "喜剧片",
    "犯罪片",
    "賭片",
    "赌片",
    "殭屍片",
    "僵尸片",
    "movie",
    "movies",
    "film",
    "films",
)
_CREDIT_OR_METADATA_TERMS = (
    "導演",
    "导演",
    "執導",
    "执导",
    "主演",
    "演員",
    "演员",
    "編劇",
    "编剧",
    "上映",
    "片長",
    "片长",
    "票房",
    "卡司",
    "director",
    "directed by",
    "actor",
    "actress",
    "cast",
    "screenwriter",
    "release date",
    "runtime",
)
_EXPLICIT_NON_MOVIE_OBJECT_TERMS = (
    "小說",
    "小说",
    "小説",
    "書籍",
    "书籍",
    "這本書",
    "这本书",
    "遊戲",
    "游戏",
    "電子遊戲",
    "电子游戏",
    "電視劇",
    "电视剧",
    "劇集",
    "剧集",
    "novel",
    "book",
    "video game",
    "game",
    "tv show",
    "tv series",
)
_UNAMBIGUOUS_OOD_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"(?:推薦|推荐|recommend|suggest).{0,32}(?:書|书|小說|小说|小説|book|novel)",
        r"(?:推薦|推荐|recommend|suggest).{0,12}(?:歌|歌曲|song|music)",
        r"(?:推薦|推荐|recommend|suggest).{0,16}(?:遊戲|游戏|video game|game)",
        r"(?:推薦|推荐|recommend|suggest).{0,16}(?:餐廳|餐厅|restaurant)",
        r"(?:這本|这本|一本|一部)\s*(?:小說|小说|小説|novel|book)",
        (
            r"(?:這部|这部|一款)\s*"
            r"(?:遊戲|游戏|電子遊戲|电子游戏|電視劇|电视剧|劇集|剧集|"
            r"video game|game|tv show|tv series)"
        ),
        (
            r"(?:的|about\s+)(?:小說|小说|小説|遊戲|游戏|電視劇|电视剧|"
            r"劇集|剧集|novel|book|video game|game|tv show|tv series)"
            r"(?:的)?(?:劇情|剧情|plot|story)"
        ),
        r"(?:今天|今日|明天|這週|这周).{0,8}(?:天氣|天气)",
        r"(?:天氣|天气).{0,8}(?:怎麼樣|怎么样|如何|預報|预报)",
        (
            r"^\s*(?:what|how)(?:'s|\s+is)?\s+(?:the\s+)?weather"
            r"(?:.{0,12}(?:today|to-day|tomorrow|forecast))?[。.!！?？]*\s*$"
        ),
        r"(?:股票|股市|比特幣|比特币|加密貨幣|加密货币|stock|crypto|bitcoin)",
        r"(?:郵件|邮件|email|改寫|改写|rewrite|translate)",
        (
            r"(?:總結|总结|審閱|审阅|分析).{0,8}"
            r"(?:這份|这份|該份|该份)(?:合同|合約|合约)"
        ),
        r"(?:summari[sz]e|review|analy[sz]e).{0,8}(?:this|the)\s+contract",
        (
            r"(?:合同|合約|合约|contract).{0,12}"
            r"(?:條款|条款|法律|簽署|签署|風險|风险|terms?|legal|sign(?:ing)?|risks?)"
        ),
        (
            r"(?:條款|条款|法律|簽署|签署|風險|风险|terms?|legal|sign(?:ing)?|risks?)"
            r".{0,12}(?:合同|合約|合约|contract)"
        ),
        r"(?:頭痛|头痛|headache).{0,24}(?:吃|用|take|藥|药|medicine)",
        r"(?:藥|药|medicine).{0,24}(?:頭痛|头痛|headache)",
        r"(?:制定|制訂|制订|make|create|build).{0,16}(?:健身|fitness|workout)",
        r"(?:健身|fitness|workout).{0,12}(?:計劃|计划|plan|routine|schedule)",
        r"(?:nba|足球|籃球|篮球|sports?\s+result|比賽結果|比赛结果)",
        r"(?:give|make|write|推薦|推荐).{0,16}(?:食譜|食谱|recipe)",
        r"(?:菜|蛋|飯|饭|food).{0,8}(?:怎麼做|怎么做|how\s+to\s+(?:cook|make))",
        r"(?:怎麼做|怎么做|how\s+to\s+(?:cook|make)).{0,8}(?:菜|蛋|飯|饭|food)",
        r"(?:學好|学好|learn).{0,10}(?:粵語|粤语|cantonese|language)",
        r"(?:python|量子力學|量子力学|quantum mechanics)",
        r"(?:法國首都|法国首都|capital of france)",
        r"(?:財報|财报|financial statements?)",
        r"(?:寫一首|写一首|write).{0,10}(?:詩|诗|poem)",
        r"^\s*(?:你好|hello|hi)[。.!！?？]*\s*$",
    )
)
_STRONG_OOD_PATTERNS = _UNAMBIGUOUS_OOD_PATTERNS


class RelevancePolicyError(RuntimeError):
    """Raised when a policy, golden fixture, or evaluation input is not authoritative."""


@dataclass(frozen=True)
class GeneralRelevancePolicy:
    """Validated immutable identity and cutoff for generic vector evidence."""

    policy_id: str
    release_id: str
    embedding_model: str
    embedding_dimension: int
    distance_metric: str
    distance_cutoff: float
    golden_sha256: str
    artifact_sha256: str
    payload: Mapping[str, object]

    @staticmethod
    def sha256_bytes(value: bytes) -> str:
        return hashlib.sha256(value).hexdigest()


def has_strong_out_of_domain_signal(question: str) -> bool:
    """Return whether bounded wording clearly requests a non-movie object or task."""
    if not isinstance(question, str) or not question.strip():
        return False
    return any(pattern.search(question) is not None for pattern in _STRONG_OOD_PATTERNS)


def has_movie_credit_or_metadata_signal(question: str) -> bool:
    """Return whether the wording explicitly asks for a governed movie field."""
    if not isinstance(question, str) or not question.strip():
        return False
    normalized = normalize_query_text(question).casefold()
    return any(
        _contains_term(normalized, term.casefold())
        for term in _CREDIT_OR_METADATA_TERMS
    )


def has_static_movie_domain_signal(question: str) -> bool:
    """Classify only deterministic text signals; release title/person signals are dynamic."""
    if not isinstance(question, str) or not question.strip():
        return False
    normalized = normalize_query_text(question).casefold()
    explicit_movie = any(_contains_term(normalized, term.casefold()) for term in _EXPLICIT_MOVIE_TERMS)
    cinematic_genres = unambiguous_movie_genres(normalized)
    recommendation_intent = has_explicit_recommendation_intent(normalized)
    controlled_list_intent = has_controlled_movie_list_intent(normalized)
    hong_kong_context = "香港" in normalized or "hong kong" in normalized
    credit_or_metadata = has_movie_credit_or_metadata_signal(normalized)
    if has_strong_out_of_domain_signal(normalized):
        return False
    explicit_non_movie_object = any(
        _contains_term(normalized, term.casefold())
        for term in _EXPLICIT_NON_MOVIE_OBJECT_TERMS
    )
    if explicit_non_movie_object and not explicit_movie:
        return False
    return bool(
        explicit_movie
        or credit_or_metadata
        or (recommendation_intent and bool(cinematic_genres))
        or (
            hong_kong_context
            and bool(cinematic_genres)
            and (controlled_list_intent or len(cinematic_genres) >= 2)
        )
    )


def _contains_term(text: str, term: str) -> bool:
    if term.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None
    return term in text


@lru_cache(maxsize=1)
def load_general_relevance_policy() -> GeneralRelevancePolicy:
    """Load and validate the packaged policy and its packaged golden bytes once."""
    try:
        policy_bytes = resources.files(_POLICY_PACKAGE).joinpath(_POLICY_RESOURCE).read_bytes()
        golden_bytes = resources.files(_POLICY_PACKAGE).joinpath(_GOLDEN_RESOURCE).read_bytes()
        payload = json.loads(policy_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise RelevancePolicyError("general relevance policy is invalid")
        canonical = (
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
        if canonical != policy_bytes:
            raise RelevancePolicyError("general relevance policy is invalid")
        return validate_general_relevance_policy(
            payload,
            golden_bytes,
            artifact_sha256=hashlib.sha256(policy_bytes).hexdigest(),
        )
    except RelevancePolicyError:
        raise
    except Exception:  # noqa: BLE001 - packaged policy loading must fail closed and redact details
        raise RelevancePolicyError("general relevance policy is invalid") from None


def validate_general_relevance_policy(
    payload: Mapping[str, object],
    golden_bytes: bytes,
    *,
    artifact_sha256: str | None = None,
) -> GeneralRelevancePolicy:
    """Validate strict policy identity against the immutable golden byte stream."""
    try:
        if not isinstance(payload, Mapping) or set(payload) != _POLICY_KEYS:
            raise RelevancePolicyError("general relevance policy is invalid")
        if any(payload.get(key) != value for key, value in _EXPECTED_POLICY.items()):
            raise RelevancePolicyError("general relevance policy is invalid")
        if not isinstance(golden_bytes, bytes) or not golden_bytes.endswith(b"\n"):
            raise RelevancePolicyError("general relevance policy is invalid")
        golden_sha256 = hashlib.sha256(golden_bytes).hexdigest()
        if golden_sha256 != payload["golden_sha256"]:
            raise RelevancePolicyError("general relevance policy is invalid")
        if artifact_sha256 is None:
            canonical = (
                json.dumps(
                    dict(payload),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
            artifact_sha256 = hashlib.sha256(canonical).hexdigest()
        if not re.fullmatch(r"[0-9a-f]{64}", artifact_sha256):
            raise RelevancePolicyError("general relevance policy is invalid")
        cutoff = payload["distance_cutoff"]
        if (
            isinstance(cutoff, bool)
            or not isinstance(cutoff, (int, float))
            or not math.isfinite(float(cutoff))
        ):
            raise RelevancePolicyError("general relevance policy is invalid")
        frozen_payload = MappingProxyType(dict(payload))
        return GeneralRelevancePolicy(
            policy_id=str(payload["policy_id"]),
            release_id=str(payload["release_id"]),
            embedding_model=str(payload["embedding_model"]),
            embedding_dimension=cast(int, payload["embedding_dimension"]),
            distance_metric=str(payload["distance_metric"]),
            distance_cutoff=float(cutoff),
            golden_sha256=golden_sha256,
            artifact_sha256=artifact_sha256,
            payload=frozen_payload,
        )
    except RelevancePolicyError:
        raise
    except Exception:  # noqa: BLE001 - arbitrary Mapping implementations must fail closed
        raise RelevancePolicyError("general relevance policy is invalid") from None


GENERAL_RELEVANCE_POLICY_SHA256 = load_general_relevance_policy().artifact_sha256
