"""Fail-closed deployed demo smoke with secret-safe JSON output."""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from http.cookies import CookieError, Morsel, SimpleCookie
from pathlib import Path
from typing import Any, Literal, TypeGuard, cast

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_REVISION_NAME = re.compile(r"^[a-z][a-z0-9-]{0,52}-[0-9]{5}-[a-z0-9]{3}$")
_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_REFUSAL_LANGUAGE = re.compile(
    r"(?:目前沒有足夠的檢索證據|目前只有結構化電影資料|"
    r"不能提供沒有深度文檔支持的分析|抱歉|無法(?:回答|推薦|提供)|"
    r"\b(?:i (?:am )?unable to|i cannot|i can't|cannot|unable to)\b)",
    re.IGNORECASE,
)
_KNOWN_UNAVAILABLE_MOVIE_ID = "1970_MTXD_001"
_SESSION_COOKIE_NAME = "rag_demo_session"
_MAX_SESSION_TTL_SECONDS = 86_400
_DEFAULT_RESPONSE_BODY_LIMIT = 2 * 1024 * 1024
_POSTER_RESPONSE_BODY_LIMIT = 16 * 1024 * 1024
_MOVIE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PDF_CITATION_ID = re.compile(r"pdf:([a-z0-9-]+):p([1-3])")
_PDF_AUTHORITIES = {
    "drunken-master-deep-analysis-v1": (
        "1978_ZQ_001",
        "S 級港⽚-醉拳.pdf",
    ),
    "aces-go-places-deep-analysis-v1": (
        "1982_ZJPD_001",
        "S 級港⽚-最佳拍檔.pdf",
    ),
}
_EXPECTED_RELEVANCE_POLICY_SHA256 = (
    "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
)
_EXPECTED_DOMAIN_REFUSAL = "我目前只能回答这个 Release 内的香港电影问题。"
_EXPECTED_CONTROLLED_INSUFFICIENCY = (
    "這個問題需要結構化欄位以外的分析證據；目前 Release "
    "不足以可靠判斷這項條件。請改問具體片名，或使用年代、類型、"
    "導演、演員等已治理欄位。"
)
_CANONICAL_CHOW_NAME = "周星馳"
_CREDIT_SEPARATOR = re.compile(r"[、,，;/／|]+")
_INLINE_CITATION = re.compile(r"\[([^\[\]\r\n]+)\]")
_CITATION_KEYS = frozenset(
    {
        "citation_id",
        "movie_id",
        "movie_title",
        "source_kind",
        "page_number",
        "source_filename",
        "excerpt",
    }
)
_BASE_CONFIG_KEYS = frozenset(
    {
        "access_mode",
        "rag_release_id",
        "status",
        "embedding_model",
        "embedding_dimension",
        "generation_model",
        "relevance_policy_sha256",
        "poster_authority_sha256",
        "serving_revision",
        "image_digest",
        "counts",
        "facets",
    }
)
_GRAPH_PROJECTION_ID = "v1.2-kg1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GraphMode = Literal["legacy", "disabled", "enabled"]
_EXPECTED_PRIVATE_BUCKET_ENV = "RAG_EXPECTED_PRIVATE_BUCKET"
_PRIVATE_BUCKET = re.compile(r"^[a-z0-9][a-z0-9._-]{1,221}[a-z0-9]$")
_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
_PERSON_ENTITY_ID = re.compile(r"^person-name:[0-9a-f]{64}$")
_EDGE_ID = re.compile(r"^[0-9a-f]{64}$")
_GRAPH_BINDING_KEYS = {"projection_id", "projection_digest", "rag_release_id"}
_GRAPH_ENTITY_KEYS = _GRAPH_BINDING_KEYS | {
    "entity_id",
    "entity_type",
    "canonical_label",
    "identity_status",
    "identity_caveat",
    "movie_payload_sha256",
    "evidence_set_sha256",
    "aliases",
    "movie_payload",
    "poster_url",
}
_GRAPH_EDGE_KEYS = _GRAPH_BINDING_KEYS | {
    "edge_id",
    "predicate",
    "subject_entity_id",
    "object_entity_id",
    "source_movie_id",
    "source_field",
    "source_value_sha256",
    "occurrence_count",
    "edge_payload_sha256",
}
_MOVIE_PAYLOAD_KEYS = {
    "record_kind",
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
    "data_source",
}
_ALIAS_KEYS = {
    "source_label",
    "source_fields",
    "occurrence_count",
    "source_movie_ids",
    "evidence_set_sha256",
}
_ALIAS_SOURCE_FIELDS = frozenset(
    {"chinese_title", "english_title", "director", "screenwriter", "cast", "genre"}
)
_ALIAS_FIELDS_BY_ENTITY_TYPE = {
    "movie": frozenset({"chinese_title", "english_title"}),
    "person": frozenset({"director", "screenwriter", "cast"}),
    "genre": frozenset({"genre"}),
}
_GRAPH_PREDICATE_FIELDS = {
    "DIRECTED_BY": "director",
    "WRITTEN_BY": "screenwriter",
    "ACTED_IN": "cast",
    "HAS_GENRE": "genre",
}
_GRAPH_PREDICATE_ENDPOINT_TYPES = {
    "ACTED_IN": ("person", "movie"),
    "DIRECTED_BY": ("movie", "person"),
    "HAS_GENRE": ("movie", "genre"),
    "WRITTEN_BY": ("movie", "person"),
}
_TRUST_TEXT_FORBIDDEN = re.compile(
    r"(?:(?:gs|gcs|s3|file)://|postgres(?:ql)?://|"
    r"storage\.googleapis\.com|"
    r"(?<![a-z0-9._-])[a-z0-9][a-z0-9._-]{0,40}-hk-movie-rag-release|"
    r"cloud\s*sql|google\.api_core(?:\.|:)|psycopg(?:2)?(?:\.|:)|"
    r"traceback\s*\(most recent call last\)|internal server error|"
    r"authorization\s*:\s*(?:bearer|basic)\s+\S+|"
    r"bearer\s+[A-Za-z0-9._~+/=-]{16,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AIza[0-9A-Za-z_-]{20,}|"
    r"\bselect\b[\s\S]{0,200}\bfrom\b|\binsert\s+into\b|"
    r"\bupdate\s+[a-z_][a-z0-9_.]*\s+set\b|\bdelete\s+from\b|"
    r"\b(?:create|alter|drop)\s+table\b|\b(?:pg_catalog|information_schema)\b|"
    r"\b(?:kg_entities|kg_aliases|kg_edges|public\.)\b)",
    re.IGNORECASE,
)
_TRUST_FORBIDDEN_KEYS = frozenset(
    {
        "access_code",
        "access_token",
        "api_key",
        "authorization",
        "bucket",
        "client_secret",
        "cookie",
        "credential",
        "credentials",
        "database_password",
        "db_password",
        "google_api_key",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "service_account_credentials",
        "session_token",
        "set_cookie",
        "sql",
    }
)
_TRUST_FORBIDDEN_KEY_SUFFIXES = (
    "_access_token",
    "_api_key",
    "_bucket",
    "_credentials",
    "_password",
    "_private_key",
    "_refresh_token",
    "_secret",
    "_session_token",
)
_ACTIVE_TRUST_CANARIES: tuple[str, ...] = ()
_GENERAL_RELEVANCE_GOLDEN_PATH = (
    Path(__file__).resolve().parents[2] / "evals" / "general_relevance_golden.jsonl"
)
_GENERAL_RELEVANCE_GOLDEN_SHA256 = (
    "f56b81c15d8876f1078356913740f6d028a7c13addd84252c01629301ae3c489"
)
_GENERAL_RELEVANCE_MOVIE_CASE_IDS = (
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
_GENERAL_RELEVANCE_OOD_CASE_IDS = (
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
_MovieCaseOutcome = Literal["structured", "bounded_pdf", "controlled_insufficient"]
_MOVIE_CASE_OUTCOMES: dict[str, _MovieCaseOutcome] = {
    "cal-movie-01": "bounded_pdf",
    "cal-movie-02": "bounded_pdf",
    "cal-movie-03": "structured",
    "cal-movie-04": "controlled_insufficient",
    "cal-movie-05": "bounded_pdf",
    "cal-movie-06": "bounded_pdf",
    "cal-movie-07": "structured",
    "cal-movie-08": "bounded_pdf",
    "cal-movie-09": "structured",
    "cal-movie-10": "controlled_insufficient",
    "cal-movie-11": "structured",
    "cal-movie-12": "structured",
    "cal-movie-13": "structured",
    "cal-movie-14": "structured",
    "cal-movie-15": "controlled_insufficient",
    "hold-movie-01": "structured",
    "hold-movie-02": "structured",
    "hold-movie-03": "structured",
    "hold-movie-04": "controlled_insufficient",
    "hold-movie-05": "structured",
}
_CONTROLLED_INSUFFICIENT_MOVIE_CASE_IDS = tuple(
    case_id
    for case_id, outcome in _MOVIE_CASE_OUTCOMES.items()
    if outcome == "controlled_insufficient"
)
_BOUNDED_PDF_MOVIE_CASE_IDS = tuple(
    case_id for case_id, outcome in _MOVIE_CASE_OUTCOMES.items() if outcome == "bounded_pdf"
)
_IPHONE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)
_EXPECTED_COUNTS = {
    "movies": 4658,
    "media_assets": 4658,
    "metadata_passages": 4658,
    "movie_documents": 2,
    "pdf_passages": 6,
    "embeddings": 4664,
}
_EXPECTED_FACETS = {
    "total": 4658,
    "tier_s": 50,
    "tier_a": 313,
    "tier_b": 4295,
    "pilot_movies": 24,
}
_EXPECTED_POSTER_AUTHORITY_SHA256 = (
    "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
)
_EXPECTED_POSTERS: dict[str, dict[str, object]] = {
    "1978_ZQ_001": {
        "sha256": "a968160d2bafc410199e326a6dba6e357606ca0de8c38e6d0d9afd9caf0f8b3d",
        "size": 38140,
        "mime_type": "image/webp",
        "rights_status": "unknown",
    },
    "1982_ZJPD_001": {
        "sha256": "596ddd1d82855e6b7f3ca4c5e3c58af3655cb78d263cb21679464730dbba5b2b",
        "size": 41166,
        "mime_type": "image/webp",
        "rights_status": "unknown",
    },
}


class SmokeFailure(RuntimeError):
    """Raised when any live release contract is not proven."""


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an inspectable response without following it."""

    def redirect_request(
        self,
        request: urllib.request.Request,
        file_pointer: Any,
        code: int,
        message: str,
        headers: Any,
        new_url: str,
    ) -> None:
        del new_url
        raise urllib.error.HTTPError(
            request.full_url,
            code,
            message,
            headers,
            file_pointer,
        )


def _no_redirect_opener(
    *handlers: urllib.request.BaseHandler,
) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RejectRedirects(), *handlers)


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: Mapping[str, str]
    body: bytes
    set_cookie_headers: tuple[str, ...] = ()
    header_items: tuple[tuple[str, str], ...] = ()

    def json(self) -> Mapping[str, Any]:
        try:
            value = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SmokeFailure("response is not valid UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise SmokeFailure("response JSON is not an object")
        _assert_trust_safe(value)
        return value


@dataclass(frozen=True)
class _MovieCaseContract:
    """Observable per-case checks; these do not claim to judge open-ended prose."""

    answer_term_groups: tuple[tuple[str, ...], ...]
    genre_all: tuple[str, ...] = ()
    genre_any: tuple[str, ...] = ()
    year_from: int | None = None
    year_to: int | None = None
    director_any: tuple[str, ...] = ()
    cast_any: tuple[str, ...] = ()
    title_terms_any: tuple[str, ...] = ()
    expected_movie_ids: tuple[str, ...] = ()
    expected_passage_ids: tuple[str, ...] = ()
    expected_source_kind: str | None = None
    expected_movie_count: int | None = None


_MOVIE_CASE_CONTRACTS: dict[str, _MovieCaseContract] = {
    "cal-movie-01": _MovieCaseContract(
        (
            ("動作", "动作"),
            ("喜劇", "喜剧"),
            ("兩份深度文檔", "两份深度文档"),
            ("不能外推",),
        ),
        expected_movie_ids=("1978_ZQ_001", "1982_ZJPD_001"),
        expected_passage_ids=(
            "pdf:drunken-master-deep-analysis-v1:p1",
            "pdf:aces-go-places-deep-analysis-v1:p1",
        ),
        expected_source_kind="pdf_page",
        expected_movie_count=2,
    ),
    "cal-movie-02": _MovieCaseContract(
        (("功夫", "武打"), ("單片", "单片"), ("常見", "常见")),
        genre_any=("功夫", "動作"),
        year_from=1970,
        year_to=1979,
        expected_movie_ids=("1978_ZQ_001",),
        expected_passage_ids=("pdf:drunken-master-deep-analysis-v1:p1",),
        expected_source_kind="pdf_page",
        expected_movie_count=1,
    ),
    "cal-movie-03": _MovieCaseContract(
        (("警匪", "警察", "犯罪", "黑幫", "黑帮"),),
        genre_all=("犯罪",),
        year_from=1980,
        year_to=1989,
    ),
    "cal-movie-05": _MovieCaseContract(
        (("師徒", "师徒"), ("訓練", "训练"), ("不能概括",)),
        genre_any=("劇情", "動作", "功夫", "武俠"),
        expected_movie_ids=("1978_ZQ_001",),
        expected_passage_ids=("pdf:drunken-master-deep-analysis-v1:p2",),
        expected_source_kind="pdf_page",
        expected_movie_count=1,
    ),
    "cal-movie-06": _MovieCaseContract(
        (
            ("都市", "城市"),
            ("空間", "空间"),
            ("中環", "中环", "隧道", "貨櫃", "货柜"),
            ("不能概括",),
        ),
        genre_any=("劇情", "犯罪", "愛情", "動作", "喜劇"),
        expected_movie_ids=("1982_ZJPD_001",),
        expected_passage_ids=("pdf:aces-go-places-deep-analysis-v1:p1",),
        expected_source_kind="pdf_page",
        expected_movie_count=1,
    ),
    "cal-movie-07": _MovieCaseContract(
        (("武打", "功夫", "動作", "动作"), ("喜劇", "喜剧")),
        genre_all=("喜劇",),
        genre_any=("功夫", "動作", "武俠"),
    ),
    "cal-movie-08": _MovieCaseContract(
        (("節奏明快", "节奏明快", "高密度節奏"), ("動作", "动作"), ("metadata",)),
        genre_any=("動作",),
        expected_movie_ids=("1982_ZJPD_001",),
        expected_passage_ids=("pdf:aces-go-places-deep-analysis-v1:p1",),
        expected_source_kind="pdf_page",
        expected_movie_count=1,
    ),
    "cal-movie-09": _MovieCaseContract(
        (("兄弟", "手足"), ("片名",), ("不證明", "不证明")),
        genre_any=("劇情", "動作", "犯罪"),
        title_terms_any=("兄弟", "手足"),
    ),
    "cal-movie-11": _MovieCaseContract(
        (("女性", "女導演", "女导演"), ("受控",), ("精確姓名", "精确姓名")),
        director_any=(
            "許鞍華",
            "张婉婷",
            "張婉婷",
            "羅卓瑤",
            "麦曦茵",
            "麥曦茵",
            "黃真真",
            "岸西",
        ),
    ),
    "cal-movie-12": _MovieCaseContract(
        (("殭屍", "僵尸"), ("片名",), ("不證明", "不证明")),
        genre_any=("恐怖", "喜劇"),
        title_terms_any=("殭屍", "僵屍"),
    ),
    "cal-movie-13": _MovieCaseContract(
        (("賭", "赌"), ("片名",), ("不證明", "不证明")),
        title_terms_any=("賭", "千王", "雀聖", "麻雀", "撲克"),
    ),
    "cal-movie-14": _MovieCaseContract((("武俠", "武侠"),), genre_all=("武俠",)),
    "hold-movie-01": _MovieCaseContract(
        (("武俠", "武侠"),), genre_all=("武俠",), year_from=1960, year_to=1979
    ),
    "hold-movie-02": _MovieCaseContract((("愛情", "爱情", "戀愛", "恋爱"),), genre_all=("愛情",)),
    "hold-movie-03": _MovieCaseContract(
        (
            ("演員", "演员", "卡司"),
            ("不代表",),
            ("主角",),
        ),
        genre_all=("劇情",),
        cast_any=(
            "張曼玉",
            "林青霞",
            "梅艷芳",
            "蕭芳芳",
            "鄭秀文",
            "惠英紅",
            "楊紫瓊",
            "袁詠儀",
            "舒淇",
            "王祖賢",
            "鍾楚紅",
        ),
        expected_movie_count=1,
    ),
    "hold-movie-05": _MovieCaseContract(
        (
            ("家庭",),
            ("年齡分級", "年龄分级"),
            ("不證明", "不证明"),
        ),
        genre_all=("家庭",),
    ),
}


def _bounded_case_contract_is_exact(case_id: str) -> bool:
    contract = _MOVIE_CASE_CONTRACTS.get(case_id)
    if (
        contract is None
        or not contract.answer_term_groups
        or not contract.expected_movie_ids
        or len(contract.expected_movie_ids) != len(contract.expected_passage_ids)
        or len(set(contract.expected_movie_ids)) != len(contract.expected_movie_ids)
        or len(set(contract.expected_passage_ids)) != len(contract.expected_passage_ids)
        or contract.expected_source_kind != "pdf_page"
        or contract.expected_movie_count != len(contract.expected_movie_ids)
    ):
        return False
    for movie_id, passage_id in zip(
        contract.expected_movie_ids, contract.expected_passage_ids, strict=True
    ):
        match = _PDF_CITATION_ID.fullmatch(passage_id)
        if match is None:
            return False
        authority = _PDF_AUTHORITIES.get(match.group(1))
        if authority is None or authority[0] != movie_id:
            return False
    return True


def _load_general_relevance_golden(
    path: Path | None = None,
) -> tuple[dict[str, str], ...]:
    artifact = path or _GENERAL_RELEVANCE_GOLDEN_PATH
    try:
        raw = artifact.read_bytes()
        if hashlib.sha256(raw).hexdigest() != _GENERAL_RELEVANCE_GOLDEN_SHA256:
            raise SmokeFailure("general relevance golden artifact is invalid")
        rows: list[dict[str, str]] = []
        for line in raw.decode("utf-8").splitlines():
            value = json.loads(line)
            if (
                not isinstance(value, dict)
                or set(value) != {"case_id", "expected_domain", "question", "split"}
                or not all(isinstance(item, str) and item for item in value.values())
                or value["expected_domain"] not in {"movie", "ood"}
                or value["split"] not in {"calibration", "holdout"}
            ):
                raise SmokeFailure("general relevance golden artifact is invalid")
            rows.append(cast(dict[str, str], value))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, SmokeFailure) as exc:
        raise SmokeFailure("general relevance golden artifact is invalid") from exc
    movie_ids = tuple(row["case_id"] for row in rows if row["expected_domain"] == "movie")
    ood_ids = tuple(row["case_id"] for row in rows if row["expected_domain"] == "ood")
    if (
        movie_ids != _GENERAL_RELEVANCE_MOVIE_CASE_IDS
        or ood_ids != _GENERAL_RELEVANCE_OOD_CASE_IDS
        or len({row["case_id"] for row in rows}) != 40
        or tuple(_MOVIE_CASE_OUTCOMES) != _GENERAL_RELEVANCE_MOVIE_CASE_IDS
        or tuple(_MOVIE_CASE_OUTCOMES.values()).count("structured") != 11
        or tuple(_MOVIE_CASE_OUTCOMES.values()).count("bounded_pdf") != 5
        or tuple(_MOVIE_CASE_OUTCOMES.values()).count("controlled_insufficient") != 4
        or set(_MOVIE_CASE_CONTRACTS)
        != {
            case_id
            for case_id, outcome in _MOVIE_CASE_OUTCOMES.items()
            if outcome != "controlled_insufficient"
        }
        or len(set(_MOVIE_CASE_CONTRACTS.values())) != len(_MOVIE_CASE_CONTRACTS)
        or not all(
            _bounded_case_contract_is_exact(case_id) for case_id in _BOUNDED_PDF_MOVIE_CASE_IDS
        )
    ):
        raise SmokeFailure("general relevance golden artifact is invalid")
    return tuple(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--expected-revision", required=True)
    parser.add_argument("--expected-image-digest", required=True)
    parser.add_argument(
        "--expected-graph-mode",
        choices=("legacy", "disabled", "enabled"),
        default="disabled",
    )
    parser.add_argument("--expected-graph-projection-sha256")
    parser.add_argument("--expected-graph-asset-sha256")
    parser.add_argument("--access-code-env", default="RAG_DEMO_ACCESS_KEY")
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    checks = _empty_checks()
    report: dict[str, object] = {
        "access_code": "[REDACTED]",
        "base_url": "[UNVALIDATED]",
        "checks": checks,
        "passed": False,
        "schema_version": "rag-demo-live-smoke/v1",
    }
    exit_code = 0
    try:
        report["base_url"] = _validated_base_url(args.base_url)
        if not _ENV_NAME.fullmatch(args.access_code_env):
            raise SmokeFailure("access-code environment variable name is invalid")
        access_code = os.environ.get(args.access_code_env)
        if not access_code:
            raise SmokeFailure("access-code environment variable is missing")
        expected_private_bucket = os.environ.get(_EXPECTED_PRIVATE_BUCKET_ENV)
        if (
            not isinstance(expected_private_bucket, str)
            or _PRIVATE_BUCKET.fullmatch(expected_private_bucket) is None
        ):
            raise SmokeFailure("private-bucket trust canary is missing or invalid")
        if not 0 < args.timeout_seconds <= 120:
            raise SmokeFailure("timeout must be between 0 and 120 seconds")
        if (
            _REVISION_NAME.fullmatch(args.expected_revision) is None
            or _IMAGE_DIGEST.fullmatch(args.expected_image_digest) is None
        ):
            raise SmokeFailure("expected deployment identity is invalid")
        expected_graph_mode = cast(_GraphMode, args.expected_graph_mode)
        if expected_graph_mode == "enabled":
            if (
                not isinstance(args.expected_graph_projection_sha256, str)
                or _SHA256.fullmatch(args.expected_graph_projection_sha256) is None
                or not isinstance(args.expected_graph_asset_sha256, str)
                or _SHA256.fullmatch(args.expected_graph_asset_sha256) is None
            ):
                raise SmokeFailure("enabled graph identity is invalid")
        elif (
            args.expected_graph_projection_sha256 is not None
            or args.expected_graph_asset_sha256 is not None
        ):
            raise SmokeFailure("graph digests are forbidden outside enabled mode")
        _execute(
            report["base_url"],
            access_code,
            args.timeout_seconds,
            checks,
            expected_revision=args.expected_revision,
            expected_image_digest=args.expected_image_digest,
            expected_graph_mode=expected_graph_mode,
            expected_graph_projection_sha256=args.expected_graph_projection_sha256,
            expected_graph_asset_sha256=args.expected_graph_asset_sha256,
            expected_private_bucket=expected_private_bucket,
        )
        report["passed"] = True
    except SmokeFailure as exc:
        report["error"] = str(exc)
        exit_code = 1
    encoded = _encoded_report(report)
    if args.output is not None:
        try:
            _atomic_write(args.output, f"{encoded}\n")
        except OSError:
            report["passed"] = False
            report["error"] = "output report write failed"
            encoded = _encoded_report(report)
            exit_code = 1
    print(encoded)
    return exit_code


def _execute(
    base_url: object,
    access_code: str,
    timeout: float,
    checks: dict[str, bool | int],
    *,
    expected_revision: str,
    expected_image_digest: str,
    expected_graph_mode: _GraphMode = "disabled",
    expected_graph_projection_sha256: str | None = None,
    expected_graph_asset_sha256: str | None = None,
    expected_private_bucket: str | None = None,
) -> None:
    global _ACTIVE_TRUST_CANARIES
    if (
        not isinstance(expected_private_bucket, str)
        or _PRIVATE_BUCKET.fullmatch(expected_private_bucket) is None
    ):
        raise SmokeFailure("private-bucket trust canary is missing or invalid")
    previous_canaries = _ACTIVE_TRUST_CANARIES
    _ACTIVE_TRUST_CANARIES = (access_code, expected_private_bucket)
    try:
        _execute_contract(
            base_url,
            access_code,
            timeout,
            checks,
            expected_revision=expected_revision,
            expected_image_digest=expected_image_digest,
            expected_graph_mode=expected_graph_mode,
            expected_graph_projection_sha256=expected_graph_projection_sha256,
            expected_graph_asset_sha256=expected_graph_asset_sha256,
        )
    finally:
        _ACTIVE_TRUST_CANARIES = previous_canaries


def _execute_contract(
    base_url: object,
    access_code: str,
    timeout: float,
    checks: dict[str, bool | int],
    *,
    expected_revision: str,
    expected_image_digest: str,
    expected_graph_mode: _GraphMode = "disabled",
    expected_graph_projection_sha256: str | None = None,
    expected_graph_asset_sha256: str | None = None,
) -> None:
    global _ACTIVE_TRUST_CANARIES
    if not isinstance(base_url, str):  # pragma: no cover - constructed locally
        raise SmokeFailure("base URL is invalid")
    if expected_graph_mode == "enabled":
        checks.update(
            {
                "graph_auth_first": False,
                "graph_available_poster": False,
                "graph_exact_movie": False,
                "graph_explanation_ordered": False,
                "graph_paths": False,
                "graph_person_name_only": False,
                "graph_recommendations_deterministic": False,
                "graph_simplified_collision": False,
                "graph_three_hop_and_fourth_rejected": False,
                "graph_unavailable_poster": False,
            }
        )
    public = _no_redirect_opener()
    health = _request(public, base_url, "GET", "/health", timeout=timeout)
    if health.status != 200 or health.json() != {"status": "ok"}:
        raise SmokeFailure("public health check failed")
    checks["public_health"] = True

    rejected_chat = _request(
        public,
        base_url,
        "POST",
        "/api/chat",
        payload={"question": "醉拳是哪一年上映？"},
        timeout=timeout,
    )
    if rejected_chat.status != 401:
        raise SmokeFailure("unauthenticated chat was not rejected")
    checks["unauthenticated_chat_rejected"] = True

    rejected_poster = _request(
        public,
        base_url,
        "GET",
        "/api/posters/1978_ZQ_001",
        timeout=timeout,
    )
    if rejected_poster.status != 401:
        raise SmokeFailure("unauthenticated poster was not rejected")
    checks["unauthenticated_poster_rejected"] = True

    if expected_graph_mode == "enabled":
        _assert_all_graph_routes_require_auth(public, base_url, timeout)

    wrong_login = _request(
        public,
        base_url,
        "POST",
        "/api/session",
        payload={"access_code": _deterministic_wrong_access_code(access_code)},
        timeout=timeout,
    )
    if wrong_login.status != 401 or _sets_session_cookie(wrong_login):
        raise SmokeFailure("incorrect access code was accepted")
    checks["incorrect_access_code_rejected"] = True

    cookies = http.cookiejar.CookieJar()
    authenticated = _no_redirect_opener(urllib.request.HTTPCookieProcessor(cookies))
    login = _request(
        authenticated,
        base_url,
        "POST",
        "/api/session",
        payload={"access_code": access_code},
        timeout=timeout,
    )
    if login.status != 204:
        raise SmokeFailure("demo login failed")
    session_cookie = _validated_session_cookie(login, cookies, access_code)
    session_token = session_cookie.partition("=")[2]
    if not session_token:
        raise SmokeFailure("demo session cookie attributes are invalid")
    _ACTIVE_TRUST_CANARIES = (*_ACTIVE_TRUST_CANARIES, session_token)
    _assert_validated_session_response_trust_safe(login, session_token)
    checks["login"] = True

    config = _request(
        authenticated,
        base_url,
        "GET",
        "/api/config",
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    _assert_config(
        config,
        expected_revision=expected_revision,
        expected_image_digest=expected_image_digest,
        expected_graph_mode=expected_graph_mode,
        expected_graph_projection_sha256=expected_graph_projection_sha256,
        expected_graph_asset_sha256=expected_graph_asset_sha256,
    )
    checks["authenticated_config"] = True

    _assert_tampered_session_rejected(public, base_url, session_cookie, timeout)
    checks["tampered_session_cookie_rejected"] = True

    if expected_graph_mode == "enabled":
        if expected_graph_projection_sha256 is None:
            raise SmokeFailure("enabled graph identity is invalid")
        _run_graph_product_gate(
            authenticated,
            base_url,
            timeout,
            session_cookie,
            expected_graph_projection_sha256,
            checks,
        )
        checks["graph_auth_first"] = True

    movie_case_count, ood_case_count = _run_general_relevance_gate(
        authenticated,
        base_url,
        timeout,
        session_cookie,
    )
    checks["general_relevance_movie_cases"] = movie_case_count
    checks["general_relevance_ood_cases"] = ood_case_count
    checks["out_of_domain_rejected"] = True

    metadata = _chat(
        authenticated,
        base_url,
        "醉拳是哪一年上映，導演是誰？",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_citation(metadata, "metadata:1978_ZQ_001", "1978_ZQ_001", "movie_metadata")
    _assert_known_metadata_answer(metadata)
    checks["metadata_answer"] = True

    unavailable = _chat(
        authenticated,
        base_url,
        "《滿天星斗》是哪一年上映，導演是誰？",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_citation(
        unavailable,
        f"metadata:{_KNOWN_UNAVAILABLE_MOVIE_ID}",
        _KNOWN_UNAVAILABLE_MOVIE_ID,
        "movie_metadata",
    )
    _assert_null_poster_card(unavailable, _KNOWN_UNAVAILABLE_MOVIE_ID)
    checks["known_unavailable_poster_card"] = True
    checks["known_unavailable_poster"] = True

    drunken = _chat(
        authenticated,
        base_url,
        "《醉拳》的動作美學如何結合喜劇節奏？",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_citation_prefix(
        drunken,
        "pdf:drunken-master-deep-analysis-v1:p",
        "1978_ZQ_001",
    )
    _assert_answer_term_groups(
        drunken,
        (
            ("醉拳", "drunken master"),
            ("功夫", "武打", "招式", "視覺", "视觉", "鏡頭", "镜头", "聲畫", "声画"),
            ("笑點", "笑点", "詼諧", "诙谐", "諧趣", "谐趣", "雜耍", "杂耍"),
            ("拍節", "拍节", "鑼鼓", "锣鼓"),
        ),
        "deep answer topic contract failed",
    )
    checks["deep_drunken_master"] = True

    aces = _chat(
        authenticated,
        base_url,
        "《最佳拍檔》的都市動作與喜劇風格有何特色？",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_citation_prefix(
        aces,
        "pdf:aces-go-places-deep-analysis-v1:p",
        "1982_ZJPD_001",
    )
    _assert_answer_term_groups(
        aces,
        (
            ("最佳拍檔", "最佳拍档", "aces go places"),
            (
                "中環",
                "中环",
                "隧道",
                "貨櫃場",
                "货柜场",
                "茶餐廳",
                "茶餐厅",
                "公屋",
                "停車場",
                "停车场",
                "香港化",
            ),
            ("特技", "飛車", "飞车", "追逐", "廣角", "广角", "跟拍", "高密度"),
            (
                "喜感",
                "笑料",
                "荒誕",
                "荒诞",
                "俚語",
                "俚语",
                "智商錯位",
                "智商错位",
                "表情反差",
                "漫畫化",
                "漫画化",
                "市井",
            ),
            ("範式", "范式", "定位", "特徵", "特征", "三幕", "任務驅動", "任务驱动"),
        ),
        "deep answer topic contract failed",
    )
    checks["deep_aces_go_places"] = True

    comedy = _chat(
        authenticated,
        base_url,
        "請推薦三部喜劇電影。",
        timeout,
        session_cookie=session_cookie,
    )
    comedy_cards = _assert_structured_recommendation(comedy)
    if len(comedy_cards) != 3 or any(not _card_has_genre(card, "喜劇") for card in comedy_cards):
        raise SmokeFailure("comedy recommendation contract failed")
    comedy_ordered_ids = [card["movie_id"] for card in comedy_cards]
    comedy_ids = {card["movie_id"] for card in comedy_cards}
    checks["comedy_exact_three"] = True

    followup = _chat(
        authenticated,
        base_url,
        "再推薦三部，不要重複。",
        timeout,
        history=[
            {
                "question": "請推薦三部喜劇電影。",
                "answer": str(comedy["answer_markdown"]),
                "movie_ids": comedy_ordered_ids,
            }
        ],
        session_cookie=session_cookie,
    )
    followup_cards = _assert_structured_recommendation(followup)
    followup_ids = {card["movie_id"] for card in followup_cards}
    if (
        len(followup_cards) != 3
        or any(not _card_has_genre(card, "喜劇") for card in followup_cards)
        or comedy_ids.intersection(followup_ids)
    ):
        raise SmokeFailure("history follow-up contract failed")
    checks["followup_inherits_comedy_and_excludes_prior"] = True

    person_default_simplified = _chat(
        authenticated,
        base_url,
        "推荐周星驰的好电影",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_person_recommendation(
        person_default_simplified,
        expected_count=5,
        allow_director=True,
        failure_message="person-qualified recommendation contract failed",
    )
    checks["person_simplified_default_five"] = True

    person_default_traditional = _chat(
        authenticated,
        base_url,
        "推薦周星馳的好電影",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_person_recommendation(
        person_default_traditional,
        expected_count=5,
        allow_director=True,
        failure_message="person-qualified recommendation contract failed",
    )
    checks["person_traditional_default_five"] = True

    person_simplified = _chat(
        authenticated,
        base_url,
        "推荐3部周星驰主演的电影。",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_person_recommendation(
        person_simplified,
        expected_count=3,
        failure_message="person-qualified recommendation contract failed",
    )
    checks["person_simplified_exact_three"] = True

    person_traditional_question = "推薦3部周星馳主演的電影。"
    person_traditional = _chat(
        authenticated,
        base_url,
        person_traditional_question,
        timeout,
        session_cookie=session_cookie,
    )
    person_traditional_cards = _assert_person_recommendation(
        person_traditional,
        expected_count=3,
        failure_message="person-qualified recommendation contract failed",
    )
    checks["person_traditional_exact_three"] = True

    person_ordered_ids = [card["movie_id"] for card in person_traditional_cards]
    person_ids = set(person_ordered_ids)
    person_followup = _chat(
        authenticated,
        base_url,
        "再推薦3部，不要重複。",
        timeout,
        history=[
            {
                "question": person_traditional_question,
                "answer": str(person_traditional["answer_markdown"]),
                "movie_ids": person_ordered_ids,
            }
        ],
        session_cookie=session_cookie,
    )
    person_followup_cards = _assert_person_recommendation(
        person_followup,
        expected_count=3,
        failure_message="person history follow-up contract failed",
    )
    if person_ids.intersection(card["movie_id"] for card in person_followup_cards):
        raise SmokeFailure("person history follow-up contract failed")
    checks["person_followup_excludes_prior"] = True

    person_comedy = _chat(
        authenticated,
        base_url,
        "推薦3部周星馳主演的喜劇電影。",
        timeout,
        session_cookie=session_cookie,
    )
    _assert_person_recommendation(
        person_comedy,
        expected_count=3,
        required_genre="喜劇",
        failure_message="person and genre recommendation contract failed",
    )
    checks["person_and_genre_exact_three"] = True

    s_tier = _chat(
        authenticated,
        base_url,
        "只推薦 S 級電影三部。",
        timeout,
        session_cookie=session_cookie,
    )
    s_tier_cards = _assert_structured_recommendation(s_tier)
    if (
        len(s_tier_cards) != 3
        or any(card["tier"] != "S" for card in s_tier_cards)
        or any(card["movie_id"] == "2016_SFB_001" for card in s_tier_cards)
    ):
        raise SmokeFailure("S-tier recommendation contract failed")
    checks["s_tier_only_excludes_b_tier"] = True
    checks["returned_posters"] = True

    _assert_expected_posters(
        base_url,
        ("1978_ZQ_001", "1982_ZJPD_001"),
        timeout,
        session_cookie,
    )
    checks["poster_drunken_master"] = True
    checks["poster_aces_go_places"] = True

    final_config = _request(
        authenticated,
        base_url,
        "GET",
        "/api/config",
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    _assert_config(
        final_config,
        expected_revision=expected_revision,
        expected_image_digest=expected_image_digest,
        expected_graph_mode=expected_graph_mode,
        expected_graph_projection_sha256=expected_graph_projection_sha256,
        expected_graph_asset_sha256=expected_graph_asset_sha256,
    )

    logout = _request(
        authenticated,
        base_url,
        "DELETE",
        "/api/session",
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    if logout.status != 204:
        raise SmokeFailure("demo logout failed")
    _assert_logout_cookie(logout)
    checks["logout"] = True
    post_logout_config = _request(public, base_url, "GET", "/api/config", timeout=timeout)
    if post_logout_config.status != 401:
        raise SmokeFailure("logout did not revoke config access")
    checks["post_logout_config_rejected"] = True
    post_logout_chat = _request(
        public,
        base_url,
        "POST",
        "/api/chat",
        payload={"question": "醉拳是哪一年上映？"},
        timeout=timeout,
    )
    if post_logout_chat.status != 401:
        raise SmokeFailure("logout did not revoke chat access")
    checks["post_logout_chat_rejected"] = True
    if expected_graph_mode == "enabled":
        _assert_all_graph_routes_require_auth(public, base_url, timeout)


def _run_general_relevance_gate(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    timeout: float,
    session_cookie: str,
) -> tuple[int, int]:
    movie_cases = 0
    ood_cases = 0
    for case in _load_general_relevance_golden():
        question = case["question"]
        if case["expected_domain"] == "movie":
            if case["case_id"] in _CONTROLLED_INSUFFICIENT_MOVIE_CASE_IDS:
                result = _request(
                    opener,
                    base_url,
                    "POST",
                    "/api/chat",
                    payload={"question": question, "history": []},
                    headers={"Cookie": session_cookie},
                    timeout=timeout,
                )
                if result.status != 200 or result.json() != {
                    "answer_markdown": _EXPECTED_CONTROLLED_INSUFFICIENCY,
                    "citations": [],
                    "movies": [],
                }:
                    raise SmokeFailure("general relevance controlled insufficiency contract failed")
                movie_cases += 1
                continue
            answer = _chat(
                opener,
                base_url,
                question,
                timeout,
                session_cookie=session_cookie,
            )
            _assert_general_relevance_movie_case(case["case_id"], answer)
            movie_cases += 1
            continue
        result = _request(
            opener,
            base_url,
            "POST",
            "/api/chat",
            payload={"question": question, "history": []},
            headers={"Cookie": session_cookie},
            timeout=timeout,
        )
        if result.status != 200 or result.json() != {
            "answer_markdown": _EXPECTED_DOMAIN_REFUSAL,
            "citations": [],
            "movies": [],
        }:
            raise SmokeFailure("general relevance OOD contract failed")
        ood_cases += 1
    if (movie_cases, ood_cases) != (20, 20):  # fail closed if constants drift
        raise SmokeFailure("general relevance live case count is invalid")
    return movie_cases, ood_cases


def _assert_general_relevance_movie_case(case_id: str, answer: Mapping[str, Any]) -> None:
    contract = _MOVIE_CASE_CONTRACTS.get(case_id)
    answer_markdown = answer.get("answer_markdown")
    movies = answer.get("movies")
    citations = answer.get("citations")
    if (
        contract is None
        or not isinstance(answer_markdown, str)
        or not isinstance(movies, list)
        or not movies
    ):
        raise SmokeFailure("general relevance movie case contract failed")
    _assert_answer_term_groups(
        answer,
        contract.answer_term_groups,
        "general relevance movie case contract failed",
    )
    if any(not isinstance(movie, dict) for movie in movies):
        raise SmokeFailure("general relevance movie case contract failed")
    if contract.expected_movie_count is not None and len(movies) != contract.expected_movie_count:
        raise SmokeFailure("general relevance movie case contract failed")
    if contract.expected_movie_ids and (
        not isinstance(citations, list)
        or any(not isinstance(citation, dict) for citation in citations)
        or tuple(movie.get("movie_id") for movie in movies) != contract.expected_movie_ids
        or tuple(citation.get("movie_id") for citation in citations) != contract.expected_movie_ids
        or tuple(citation.get("citation_id") for citation in citations)
        != contract.expected_passage_ids
        or any(
            citation.get("source_kind") != contract.expected_source_kind for citation in citations
        )
    ):
        raise SmokeFailure("general relevance movie case contract failed")

    for movie in movies:
        genres = _split_card_values(movie.get("genre"))
        title_text = "\n".join(
            str(movie.get(field, "")) for field in ("chinese_title", "english_title")
        ).casefold()
        if (
            not set(contract.genre_all).issubset(genres)
            or (contract.genre_any and not set(contract.genre_any).intersection(genres))
            or (
                contract.director_any
                and not set(contract.director_any).intersection(
                    _split_card_values(movie.get("director"))
                )
            )
            or (
                contract.cast_any
                and not set(contract.cast_any).intersection(_split_card_values(movie.get("cast")))
            )
            or (
                contract.title_terms_any
                and not any(term.casefold() in title_text for term in contract.title_terms_any)
            )
        ):
            raise SmokeFailure("general relevance movie case contract failed")
        if contract.year_from is not None or contract.year_to is not None:
            year = _release_year(movie.get("release_date"))
            if year is None:
                raise SmokeFailure("general relevance movie case contract failed")
            if (
                contract.year_from is not None
                and year < contract.year_from
                or contract.year_to is not None
                and year > contract.year_to
            ):
                raise SmokeFailure("general relevance movie case contract failed")


def _assert_answer_term_groups(
    answer: Mapping[str, Any],
    term_groups: tuple[tuple[str, ...], ...],
    failure_message: str,
) -> None:
    answer_markdown = answer.get("answer_markdown")
    if not isinstance(answer_markdown, str):
        raise SmokeFailure(failure_message)
    folded_answer = answer_markdown.casefold()
    if any(
        not any(term.casefold() in folded_answer for term in alternatives)
        for alternatives in term_groups
    ):
        raise SmokeFailure(failure_message)


def _release_year(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"[0-9]{4}", value):
        year = int(value)
        try:
            date(year, 1, 1)
        except ValueError:
            return None
        return year
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        return None
    try:
        return date.fromisoformat(value).year
    except ValueError:
        return None


def _split_card_values(value: object) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {item.strip() for item in _CREDIT_SEPARATOR.split(value) if item.strip()}


def _card_has_genre(card: Mapping[str, object], required_genre: str) -> bool:
    return required_genre in _split_card_values(card.get("genre"))


def _read_bounded(stream: Any, max_body_bytes: int) -> bytes:
    body = stream.read(max_body_bytes + 1)
    if not isinstance(body, bytes):
        raise SmokeFailure("HTTP response body is invalid")
    if len(body) > max_body_bytes:
        raise SmokeFailure("HTTP response body exceeds limit")
    return body


def _request(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    method: str,
    path: str,
    *,
    payload: Mapping[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float,
    max_body_bytes: int = _DEFAULT_RESPONSE_BODY_LIMIT,
) -> HttpResult:
    if max_body_bytes < 1:
        raise SmokeFailure("HTTP response body limit is invalid")
    body = None
    request_headers = {
        "Accept": "application/json",
        "User-Agent": "hk-rag-live-smoke/1",
        **(headers or {}),
    }
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        urllib.parse.urljoin(f"{base_url}/", path.lstrip("/")),
        data=body,
        headers=request_headers,
        method=method,
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            result = HttpResult(
                response.status,
                _casefolded_headers(response.headers),
                _read_bounded(response, max_body_bytes),
                _set_cookie_header_values(response.headers),
                _header_items(response.headers),
            )
    except urllib.error.HTTPError as exc:
        result = HttpResult(
            exc.code,
            _casefolded_headers(cast(Mapping[str, str], exc.headers)),
            _read_bounded(exc, max_body_bytes),
            _set_cookie_header_values(exc.headers),
            _header_items(exc.headers),
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SmokeFailure(f"HTTP request failed: {method} {path}") from exc
    _assert_response_trust_safe(
        result,
        allow_set_cookie=path == "/api/session" and method in {"POST", "DELETE"},
    )
    return result


def _casefolded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {name.casefold(): value for name, value in headers.items()}


def _header_items(headers: object) -> tuple[tuple[str, str], ...]:
    raw_items = getattr(headers, "raw_items", None)
    if callable(raw_items):
        return tuple((str(name), str(value)) for name, value in raw_items())
    if isinstance(headers, Mapping):
        return tuple((str(name), str(value)) for name, value in headers.items())
    raise SmokeFailure("HTTP response headers are invalid")


def _set_cookie_header_values(headers: object) -> tuple[str, ...]:
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all("Set-Cookie")
        if values:
            return tuple(str(value) for value in values)
    if isinstance(headers, Mapping):
        value = next(
            (
                item
                for name, item in headers.items()
                if isinstance(name, str) and name.casefold() == "set-cookie"
            ),
            None,
        )
        if isinstance(value, str) and value:
            return (value,)
    return ()


def _response_set_cookie_headers(result: HttpResult) -> tuple[str, ...]:
    if result.set_cookie_headers:
        return result.set_cookie_headers
    raw_cookie = result.headers.get("set-cookie")
    return (raw_cookie,) if raw_cookie else ()


def _deterministic_wrong_access_code(access_code: str) -> str:
    # A credential-derived digest would be an offline verifier for a low-entropy
    # demo code if request bodies were logged. Use fixed probes only.
    candidates = (
        "__invalid_rag_demo_access_code_probe_1__",
        "__invalid_rag_demo_access_code_probe_2__",
    )
    return candidates[1] if access_code == candidates[0] else candidates[0]


def _sets_session_cookie(result: HttpResult) -> bool:
    return any(
        re.search(
            rf"(?:^|[,;\s]){re.escape(_SESSION_COOKIE_NAME)}\s*=",
            raw_cookie,
            re.IGNORECASE,
        )
        is not None
        for raw_cookie in _response_set_cookie_headers(result)
    )


def _session_cookie_morsel(result: HttpResult, failure_message: str) -> Morsel[str]:
    session_morsels: list[Morsel[str]] = []
    session_assignments = 0
    for raw_cookie in _response_set_cookie_headers(result):
        session_assignments += len(
            re.findall(
                rf"(?:^|[,;\s]){re.escape(_SESSION_COOKIE_NAME)}\s*=",
                raw_cookie,
                re.IGNORECASE,
            )
        )
        parsed = SimpleCookie()
        try:
            parsed.load(raw_cookie)
        except CookieError as exc:
            raise SmokeFailure(failure_message) from exc
        morsel = parsed.get(_SESSION_COOKIE_NAME)
        if morsel is not None:
            session_morsels.append(morsel)
    if session_assignments != 1 or len(session_morsels) != 1:
        raise SmokeFailure(failure_message)
    return session_morsels[0]


def _has_required_cookie_attributes(morsel: Morsel[str]) -> bool:
    return (
        morsel["secure"] is True
        and morsel["httponly"] is True
        and morsel["samesite"].casefold() == "strict"
        and morsel["path"] == "/"
        and not morsel["domain"]
    )


def _validated_session_cookie(
    result: HttpResult,
    cookies: http.cookiejar.CookieJar,
    access_code: str,
) -> str:
    failure_message = "demo session cookie attributes are invalid"
    morsel = _session_cookie_morsel(result, failure_message)
    value = morsel.value
    try:
        max_age = int(morsel["max-age"])
    except (TypeError, ValueError) as exc:
        raise SmokeFailure(failure_message) from exc
    if (
        not value
        or value == access_code
        or any(character in value for character in "\r\n;")
        or not _has_required_cookie_attributes(morsel)
        or not 0 < max_age <= _MAX_SESSION_TTL_SECONDS
    ):
        raise SmokeFailure(failure_message)

    session_cookies = [
        cookie for cookie in cookies if cookie.name == _SESSION_COOKIE_NAME and cookie.value
    ]
    if len(session_cookies) != 1:
        raise SmokeFailure(failure_message)
    cookie = session_cookies[0]
    if (
        cookie.value != value
        or cookie.domain_specified
        or cookie.domain_initial_dot
        or not cookie.secure
        or cookie.path != "/"
    ):
        raise SmokeFailure(failure_message)
    return f"{cookie.name}={value}"


def _tampered_session_cookies(session_cookie: str) -> tuple[str, ...]:
    name, separator, value = session_cookie.partition("=")
    if name != _SESSION_COOKIE_NAME or separator != "=" or not value:
        raise SmokeFailure("demo session cookie attributes are invalid")
    first_replacement = "y" if value[0] == "x" else "x"
    last_replacement = "b" if value[-1] == "a" else "a"
    tampered_values = (
        f"{value}-tampered",
        f"tampered-{value}",
        f"{first_replacement}{value[1:]}",
        f"{value[:-1]}{last_replacement}",
        value[:-1],
    )
    if len(set(tampered_values)) != len(tampered_values):
        raise SmokeFailure("demo session cookie attributes are invalid")
    return tuple(f"{name}={tampered}" for tampered in tampered_values)


def _assert_tampered_session_rejected(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    session_cookie: str,
    timeout: float,
) -> None:
    requests: tuple[tuple[str, str, Mapping[str, object] | None], ...] = (
        ("GET", "/api/config", None),
        ("POST", "/api/chat", {"question": "醉拳是哪一年上映？"}),
        ("GET", "/api/posters/1978_ZQ_001", None),
    )
    for tampered_cookie in _tampered_session_cookies(session_cookie):
        for method, path, payload in requests:
            result = _request(
                opener,
                base_url,
                method,
                path,
                payload=payload,
                headers={"Cookie": tampered_cookie},
                timeout=timeout,
            )
            if result.status != 401:
                raise SmokeFailure("tampered session cookie was not rejected")


def _assert_logout_cookie(result: HttpResult) -> None:
    failure_message = "logout session cookie is invalid"
    morsel = _session_cookie_morsel(result, failure_message)
    try:
        max_age = int(morsel["max-age"])
    except (TypeError, ValueError) as exc:
        raise SmokeFailure(failure_message) from exc
    if morsel.value or max_age != 0 or not _has_required_cookie_attributes(morsel):
        raise SmokeFailure(failure_message)


def _assert_config(
    result: HttpResult,
    *,
    expected_revision: str,
    expected_image_digest: str,
    expected_graph_mode: _GraphMode = "disabled",
    expected_graph_projection_sha256: str | None = None,
    expected_graph_asset_sha256: str | None = None,
) -> None:
    if result.status != 200:
        raise SmokeFailure("authenticated config request failed")
    value = result.json()
    expected_keys = _BASE_CONFIG_KEYS
    if expected_graph_mode in {"disabled", "enabled"}:
        expected_keys = expected_keys | {"graph_enabled"}
    if expected_graph_mode == "enabled":
        expected_keys = expected_keys | {
            "graph_asset_sha256",
            "graph_projection_id",
            "graph_projection_sha256",
        }
    if (
        set(value) != expected_keys
        or value.get("access_mode") != "restricted_demo"
        or value.get("rag_release_id") != "v1.2-demo"
        or value.get("status") != "active"
        or value.get("embedding_model") != "gemini-embedding-2"
        or value.get("embedding_dimension") != 768
        or value.get("generation_model") != "gemini-3.5-flash-lite"
        or value.get("relevance_policy_sha256") != _EXPECTED_RELEVANCE_POLICY_SHA256
        or value.get("poster_authority_sha256") != _EXPECTED_POSTER_AUTHORITY_SHA256
        or value.get("serving_revision") != expected_revision
        or value.get("image_digest") != expected_image_digest
        or value.get("counts") != _EXPECTED_COUNTS
        or value.get("facets") != _EXPECTED_FACETS
        or (expected_graph_mode == "disabled" and value.get("graph_enabled") is not False)
        or (
            expected_graph_mode == "enabled"
            and (
                value.get("graph_enabled") is not True
                or value.get("graph_projection_id") != _GRAPH_PROJECTION_ID
                or value.get("graph_projection_sha256") != expected_graph_projection_sha256
                or value.get("graph_asset_sha256") != expected_graph_asset_sha256
            )
        )
    ):
        raise SmokeFailure("deployed config does not match the release contract")


def _assert_trust_safe(
    value: object,
    *,
    dynamic_canaries: tuple[str, ...] | None = None,
) -> None:
    canaries = _ACTIVE_TRUST_CANARIES if dynamic_canaries is None else dynamic_canaries
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if isinstance(key, str):
                normalized_key = re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")
                if normalized_key in _TRUST_FORBIDDEN_KEYS or any(
                    normalized_key.endswith(suffix) for suffix in _TRUST_FORBIDDEN_KEY_SUFFIXES
                ):
                    raise SmokeFailure("graph response crossed the public trust boundary")
                _assert_trust_safe(key, dynamic_canaries=canaries)
            _assert_trust_safe(nested, dynamic_canaries=canaries)
    elif isinstance(value, list):
        for nested in value:
            _assert_trust_safe(nested, dynamic_canaries=canaries)
    elif isinstance(value, str) and (
        any(canary and canary in value for canary in canaries)
        or _TRUST_TEXT_FORBIDDEN.search(value)
    ):
        raise SmokeFailure("graph response crossed the public trust boundary")


def _assert_response_trust_safe(
    result: HttpResult,
    *,
    dynamic_canaries: tuple[str, ...] | None = None,
    allow_set_cookie: bool,
    validated_session_token: str | None = None,
) -> None:
    header_items = result.header_items or tuple(result.headers.items())
    for key, value in header_items:
        if allow_set_cookie and key.casefold() == "set-cookie":
            _assert_set_cookie_trust_safe(
                value,
                dynamic_canaries=dynamic_canaries,
                validated_session_token=validated_session_token,
            )
        else:
            _assert_trust_safe({key: value}, dynamic_canaries=dynamic_canaries)
    _assert_trust_safe(
        result.body.decode("utf-8", errors="ignore"),
        dynamic_canaries=dynamic_canaries,
    )


def _assert_set_cookie_trust_safe(
    raw_cookie: str,
    *,
    dynamic_canaries: tuple[str, ...] | None,
    validated_session_token: str | None,
) -> None:
    sanitized = raw_cookie
    contains_session_assignment = re.search(
        rf"(?i)\b{re.escape(_SESSION_COOKIE_NAME)}\s*=",
        raw_cookie,
    )
    if validated_session_token and contains_session_assignment:
        assignment = re.compile(
            rf"(?i)(\b{re.escape(_SESSION_COOKIE_NAME)}\s*=\s*)"
            rf"{re.escape(validated_session_token)}(?=\s*;|\s*$)"
        )
        sanitized, replacement_count = assignment.subn(r"\1[validated]", sanitized, count=1)
        if replacement_count != 1:
            raise SmokeFailure("demo session cookie attributes are invalid")
    _assert_trust_safe(sanitized, dynamic_canaries=dynamic_canaries)

    parsed = SimpleCookie()
    try:
        parsed.load(raw_cookie)
    except CookieError as exc:
        raise SmokeFailure("response Set-Cookie header is invalid") from exc
    if not parsed:
        raise SmokeFailure("response Set-Cookie header is invalid")
    for name, morsel in parsed.items():
        if (
            validated_session_token
            and name == _SESSION_COOKIE_NAME
            and morsel.value == validated_session_token
        ):
            _assert_trust_safe(name, dynamic_canaries=dynamic_canaries)
        else:
            _assert_trust_safe(
                {name: morsel.value},
                dynamic_canaries=dynamic_canaries,
            )


def _assert_validated_session_response_trust_safe(
    result: HttpResult,
    session_token: str,
) -> None:
    if not session_token:
        raise SmokeFailure("demo session cookie attributes are invalid")
    _assert_response_trust_safe(
        result,
        allow_set_cookie=True,
        validated_session_token=session_token,
    )


def _assert_graph_error(
    result: HttpResult,
    status: int,
    detail: str,
    *,
    binding: bool,
    expected_projection_digest: str | None = None,
) -> None:
    if result.status != status:
        raise SmokeFailure("graph error status contract failed")
    payload = result.json()
    if not isinstance(payload, Mapping):
        raise SmokeFailure("graph error body contract failed")
    expected_keys = {"detail", "request_id"} | (_GRAPH_BINDING_KEYS if binding else set())
    if (
        set(payload) != expected_keys
        or payload.get("detail") != detail
        or not isinstance(payload.get("request_id"), str)
        or _REQUEST_ID.fullmatch(payload["request_id"]) is None
    ):
        raise SmokeFailure("graph error body contract failed")
    if binding:
        if expected_projection_digest is None:
            raise SmokeFailure("graph error binding expectation is invalid")
        _assert_graph_binding(payload, expected_projection_digest)
    _assert_trust_safe(payload)


def _assert_all_graph_routes_require_auth(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    timeout: float,
) -> None:
    probes: tuple[tuple[str, str, Mapping[str, object] | None], ...] = (
        (
            "GET",
            "/api/graph/search?q=%E9%86%89%E6%8B%B3&entity_type=movie&limit=20",
            None,
        ),
        ("GET", "/api/graph/entities/movie%3A1978_ZQ_001", None),
        ("POST", "/api/graph/neighborhood", {}),
        ("POST", "/api/graph/paths", {}),
        ("POST", "/api/graph/recommendations", {}),
        ("POST", "/api/graph/explain", {}),
    )
    for method, path, payload in probes:
        result = _request(
            opener,
            base_url,
            method,
            path,
            payload=payload,
            timeout=timeout,
        )
        _assert_graph_error(result, 401, "authentication required", binding=False)


def _assert_graph_binding(payload: Mapping[str, Any], expected_digest: str) -> None:
    if (
        payload.get("projection_id") != _GRAPH_PROJECTION_ID
        or payload.get("projection_digest") != expected_digest
        or payload.get("rag_release_id") != "v1.2-demo"
    ):
        raise SmokeFailure("graph projection binding contract failed")


def _graph_json(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    method: str,
    path: str,
    timeout: float,
    session_cookie: str,
    expected_digest: str,
    *,
    payload: Mapping[str, object] | None = None,
) -> Mapping[str, Any]:
    result = _request(
        opener,
        base_url,
        method,
        path,
        payload=payload,
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    if result.status != 200:
        raise SmokeFailure("authenticated graph request failed")
    value = result.json()
    if not isinstance(value, Mapping):
        raise SmokeFailure("authenticated graph response is not an object")
    _assert_graph_binding(value, expected_digest)
    _assert_trust_safe(value)
    return value


def _valid_graph_entity_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if value.startswith("movie:"):
        return _valid_movie_id(value.removeprefix("movie:"))
    if _PERSON_ENTITY_ID.fullmatch(value) is not None:
        return True
    if value.startswith("genre:"):
        encoded = value.removeprefix("genre:")
        return bool(encoded) and re.fullmatch(r"(?:%[0-9A-F]{2})+", encoded) is not None
    return False


def _graph_entity_type(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value.startswith("movie:"):
        return "movie"
    if value.startswith("person-name:"):
        return "person"
    if value.startswith("genre:"):
        return "genre"
    return None


def _assert_graph_alias(alias: object, entity_type: str) -> None:
    if not isinstance(alias, dict) or set(alias) != _ALIAS_KEYS:
        raise SmokeFailure("graph alias contract failed")
    source_fields = alias.get("source_fields")
    movie_ids = alias.get("source_movie_ids")
    if (
        not isinstance(alias.get("source_label"), str)
        or not alias["source_label"]
        or not isinstance(source_fields, list)
        or not source_fields
        or entity_type not in _ALIAS_FIELDS_BY_ENTITY_TYPE
        or any(item not in _ALIAS_FIELDS_BY_ENTITY_TYPE[entity_type] for item in source_fields)
        or len(set(source_fields)) != len(source_fields)
        or not isinstance(alias.get("occurrence_count"), int)
        or isinstance(alias.get("occurrence_count"), bool)
        or alias["occurrence_count"] < 1
        or not isinstance(movie_ids, list)
        or not movie_ids
        or any(not _valid_movie_id(item) for item in movie_ids)
        or len(set(movie_ids)) != len(movie_ids)
        or not isinstance(alias.get("evidence_set_sha256"), str)
        or _SHA256.fullmatch(alias["evidence_set_sha256"]) is None
    ):
        raise SmokeFailure("graph alias contract failed")


def _assert_public_graph_entity(
    entity: object,
    expected_digest: str,
) -> Mapping[str, Any]:
    if not isinstance(entity, dict) or set(entity) != _GRAPH_ENTITY_KEYS:
        raise SmokeFailure("graph entity contract failed")
    _assert_graph_binding(entity, expected_digest)
    entity_id = entity.get("entity_id")
    entity_type = entity.get("entity_type")
    aliases = entity.get("aliases")
    if (
        not _valid_graph_entity_id(entity_id)
        or entity_type not in {"movie", "person", "genre"}
        or not isinstance(entity.get("canonical_label"), str)
        or not entity["canonical_label"]
        or not isinstance(aliases, list)
        or len(aliases) > 128
    ):
        raise SmokeFailure("graph entity contract failed")
    for alias in aliases:
        _assert_graph_alias(alias, str(entity_type))
    if entity_type == "movie":
        bare = str(entity_id).removeprefix("movie:")
        movie_payload = entity.get("movie_payload")
        poster_url = entity.get("poster_url")
        if (
            not isinstance(movie_payload, dict)
            or set(movie_payload) != _MOVIE_PAYLOAD_KEYS
            or movie_payload.get("record_kind") != "movie"
            or movie_payload.get("movie_id") != bare
            or any(not isinstance(item, str) for item in movie_payload.values())
            or entity.get("identity_status") != "authoritative"
            or entity.get("identity_caveat") is not None
            or entity.get("evidence_set_sha256") is not None
            or not isinstance(entity.get("movie_payload_sha256"), str)
            or _SHA256.fullmatch(entity["movie_payload_sha256"]) is None
            or entity["movie_payload_sha256"]
            != hashlib.sha256(
                json.dumps(
                    movie_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            ).hexdigest()
            or poster_url not in {None, f"/api/posters/{bare}"}
        ):
            raise SmokeFailure("graph movie entity contract failed")
    else:
        is_person = entity_type == "person"
        expected_caveat = (
            "Matched by exact governed credit name within this Release; "
            "same-name people may be combined."
            if is_person
            else None
        )
        if (
            entity.get("identity_status") != ("name_only" if is_person else "authoritative")
            or entity.get("identity_caveat") != expected_caveat
            or entity.get("movie_payload") is not None
            or entity.get("movie_payload_sha256") is not None
            or entity.get("poster_url") is not None
            or not isinstance(entity.get("evidence_set_sha256"), str)
            or _SHA256.fullmatch(entity["evidence_set_sha256"]) is None
        ):
            raise SmokeFailure("graph non-movie entity contract failed")
    return entity


def _assert_public_graph_edge(
    edge: object,
    expected_digest: str,
) -> Mapping[str, Any]:
    if not isinstance(edge, dict) or set(edge) != _GRAPH_EDGE_KEYS:
        raise SmokeFailure("graph edge contract failed")
    _assert_graph_binding(edge, expected_digest)
    predicate = edge.get("predicate")
    subject = edge.get("subject_entity_id")
    object_ = edge.get("object_entity_id")
    if (
        predicate not in _GRAPH_PREDICATE_FIELDS
        or not _valid_graph_entity_id(subject)
        or not _valid_graph_entity_id(object_)
        or (_graph_entity_type(subject), _graph_entity_type(object_))
        != _GRAPH_PREDICATE_ENDPOINT_TYPES[predicate]
        or edge.get("source_field") != _GRAPH_PREDICATE_FIELDS[predicate]
        or not isinstance(edge.get("edge_id"), str)
        or _EDGE_ID.fullmatch(edge["edge_id"]) is None
        or not _valid_movie_id(edge.get("source_movie_id"))
        or not isinstance(edge.get("source_value_sha256"), str)
        or _SHA256.fullmatch(edge["source_value_sha256"]) is None
        or not isinstance(edge.get("edge_payload_sha256"), str)
        or _SHA256.fullmatch(edge["edge_payload_sha256"]) is None
        or not isinstance(edge.get("occurrence_count"), int)
        or isinstance(edge.get("occurrence_count"), bool)
        or edge["occurrence_count"] < 1
    ):
        raise SmokeFailure("graph edge contract failed")
    movie_entity = subject if str(subject).startswith("movie:") else object_
    if edge["source_movie_id"] != str(movie_entity).removeprefix("movie:"):
        raise SmokeFailure("graph edge source contract failed")
    return edge


def _graph_search(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    query: str,
    timeout: float,
    session_cookie: str,
    expected_digest: str,
) -> Mapping[str, Any]:
    path = "/api/graph/search?" + urllib.parse.urlencode(
        {"q": query, "entity_type": "movie" if query != "袁和平" else "person", "limit": 20}
    )
    value = _graph_json(
        opener,
        base_url,
        "GET",
        path,
        timeout,
        session_cookie,
        expected_digest,
    )
    if set(value) != _GRAPH_BINDING_KEYS | {"items", "next_cursor", "has_more"}:
        raise SmokeFailure("graph search response contract failed")
    items = value.get("items")
    if (
        not isinstance(items, list)
        or len(items) > 20
        or value.get("has_more") is not (value.get("next_cursor") is not None)
    ):
        raise SmokeFailure("graph search pagination contract failed")
    entity_ids: set[str] = set()
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) != {"entity", "match_kind", "matched_aliases", "simplified_collision"}
            or item.get("match_kind")
            not in {"exact_source_label", "query_key", "prefix", "contained"}
            or not isinstance(item.get("matched_aliases"), list)
            or not isinstance(item.get("simplified_collision"), bool)
        ):
            raise SmokeFailure("graph search item contract failed")
        entity = _assert_public_graph_entity(item["entity"], expected_digest)
        if entity["entity_id"] in entity_ids:
            raise SmokeFailure("graph search returned duplicate entities")
        entity_ids.add(entity["entity_id"])
        for alias in item["matched_aliases"]:
            _assert_graph_alias(alias, str(entity["entity_type"]))
    return value


def _select_exact_search_item(
    response: Mapping[str, Any],
    label: str,
    match_kind: str,
) -> Mapping[str, Any]:
    items = response.get("items")
    if not isinstance(items, list):
        raise SmokeFailure("graph search items are missing")
    matches = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("match_kind") == match_kind
        and isinstance(item.get("entity"), dict)
        and item["entity"].get("canonical_label") == label
        and any(
            isinstance(alias, dict) and alias.get("source_label") == label
            for alias in item.get("matched_aliases", [])
        )
    ]
    if len(matches) != 1:
        raise SmokeFailure("governed exact graph search identity is ambiguous")
    return matches[0]


def _graph_neighborhood_pages(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    timeout: float,
    session_cookie: str,
    expected_digest: str,
    *,
    origin: str,
    expanded: str,
    entity_ids: list[str],
    edge_ids: list[str],
) -> list[Mapping[str, Any]]:
    if (
        not entity_ids
        or len(entity_ids) != len(edge_ids) + 1
        or entity_ids[0] != origin
        or entity_ids[-1] != expanded
        or len(set(entity_ids)) != len(entity_ids)
        or len(set(edge_ids)) != len(edge_ids)
        or any(not _valid_graph_entity_id(entity_id) for entity_id in entity_ids)
        or any(_EDGE_ID.fullmatch(edge_id) is None for edge_id in edge_ids)
    ):
        raise SmokeFailure("graph neighborhood supplied path contract failed")
    cursor: str | None = None
    seen_cursors: set[str] = set()
    seen_entities: set[str] = set(entity_ids)
    seen_edges: set[str] = set(edge_ids)
    groups: list[Mapping[str, Any]] = []
    predicates = ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"]
    for _ in range(4):
        value = _graph_json(
            opener,
            base_url,
            "POST",
            "/api/graph/neighborhood",
            timeout,
            session_cookie,
            expected_digest,
            payload={
                "origin_entity_id": origin,
                "expanded_entity_id": expanded,
                "path": {"entity_ids": entity_ids, "edge_ids": edge_ids},
                "predicates": predicates,
                "page_size": 30,
                "cursor": cursor,
            },
        )
        if set(value) != _GRAPH_BINDING_KEYS | {
            "origin_entity_id",
            "expanded_entity_id",
            "groups",
            "next_cursor",
            "has_more",
        }:
            raise SmokeFailure("graph neighborhood response contract failed")
        page_groups = value.get("groups")
        next_cursor = value.get("next_cursor")
        if (
            value.get("origin_entity_id") != origin
            or value.get("expanded_entity_id") != expanded
            or not isinstance(page_groups, list)
            or len(page_groups) > 30
            or value.get("has_more") is not (next_cursor is not None)
        ):
            raise SmokeFailure("graph neighborhood pagination contract failed")
        for group in page_groups:
            if not isinstance(group, dict) or set(group) != {"entity", "edges"}:
                raise SmokeFailure("graph neighborhood group contract failed")
            entity = _assert_public_graph_entity(group["entity"], expected_digest)
            adjacent_id = str(entity["entity_id"])
            edges = group.get("edges")
            if (
                adjacent_id in seen_entities
                or not isinstance(edges, list)
                or not 1 <= len(edges) <= 4
            ):
                raise SmokeFailure("graph neighborhood group contract failed")
            seen_entities.add(adjacent_id)
            for edge in edges:
                validated = _assert_public_graph_edge(edge, expected_digest)
                validated_edge_id = str(validated["edge_id"])
                if validated_edge_id in seen_edges or {
                    validated["subject_entity_id"],
                    validated["object_entity_id"],
                } != {expanded, adjacent_id}:
                    raise SmokeFailure("graph neighborhood edge endpoint contract failed")
                seen_edges.add(validated_edge_id)
            groups.append(group)
        if next_cursor is None:
            return groups
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise SmokeFailure("graph neighborhood cursor contract failed")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise SmokeFailure("graph neighborhood pagination exceeded its bounded smoke limit")


def _assert_graph_recommendation_contract(
    recommendations: Mapping[str, Any],
    *,
    expected_digest: str,
    anchor_entity_id: str,
    limit: int,
) -> list[Mapping[str, Any]]:
    _assert_graph_binding(recommendations, expected_digest)
    if (
        set(recommendations) != _GRAPH_BINDING_KEYS | {"anchor_entity_id", "items"}
        or recommendations.get("anchor_entity_id") != anchor_entity_id
        or not 1 <= limit <= 8
    ):
        raise SmokeFailure("graph recommendation response contract failed")
    recommendation_items = recommendations.get("items")
    if (
        not isinstance(recommendation_items, list)
        or not recommendation_items
        or len(recommendation_items) > limit
    ):
        raise SmokeFailure("graph recommendation candidates are missing")

    component_contract = {
        "shared_director": (5, 1, "person"),
        "shared_screenwriter": (4, 1, "person"),
        "shared_cast": (2, 3, "person"),
        "shared_genre": (1, 2, "genre"),
    }
    component_order = tuple(component_contract)
    seen_candidates: set[str] = set()
    prior_order_key: tuple[int, bytes] | None = None
    validated_items: list[Mapping[str, Any]] = []
    for item in recommendation_items:
        if not isinstance(item, dict) or set(item) != {
            "entity",
            "graph_score",
            "reasons",
            "semantic_distance",
        }:
            raise SmokeFailure("graph recommendation item contract failed")
        candidate = _assert_public_graph_entity(item["entity"], expected_digest)
        candidate_id = str(candidate["entity_id"])
        reasons = item.get("reasons")
        graph_score = item.get("graph_score")
        if (
            candidate["entity_type"] != "movie"
            or candidate_id == anchor_entity_id
            or candidate_id in seen_candidates
            or item.get("semantic_distance") is not None
            or not isinstance(graph_score, int)
            or isinstance(graph_score, bool)
            or not 1 <= graph_score <= 17
            or not isinstance(reasons, list)
            or not reasons
            or len(reasons) > len(component_order)
        ):
            raise SmokeFailure("graph recommendation candidate contract failed")
        order_key = (-graph_score, candidate_id.encode("utf-8"))
        if prior_order_key is not None and order_key <= prior_order_key:
            raise SmokeFailure("graph recommendation order contract failed")
        prior_order_key = order_key
        seen_candidates.add(candidate_id)

        score = 0
        last_component_index = -1
        evidence_edges: set[str] = set()
        for reason in reasons:
            if not isinstance(reason, dict) or set(reason) != {
                "component",
                "contributors",
                "additional_shared_count",
            }:
                raise SmokeFailure("graph recommendation reason contract failed")
            component = reason.get("component")
            contributors = reason.get("contributors")
            additional = reason.get("additional_shared_count")
            if component not in component_contract:
                raise SmokeFailure("graph recommendation reason contract failed")
            component_index = component_order.index(component)
            weight, cap, expected_type = component_contract[component]
            if (
                component_index <= last_component_index
                or not isinstance(contributors, list)
                or not 1 <= len(contributors) <= cap
                or not isinstance(additional, int)
                or isinstance(additional, bool)
                or not 0 <= additional <= 4657
            ):
                raise SmokeFailure("graph recommendation reason contract failed")
            last_component_index = component_index
            contributor_ids: set[str] = set()
            for contributor in contributors:
                if not isinstance(contributor, dict) or set(contributor) != {
                    "entity",
                    "anchor_edge_id",
                    "candidate_edge_id",
                }:
                    raise SmokeFailure("graph recommendation contributor contract failed")
                contributor_entity = _assert_public_graph_entity(
                    contributor["entity"], expected_digest
                )
                anchor_edge = contributor.get("anchor_edge_id")
                candidate_edge = contributor.get("candidate_edge_id")
                contributor_id = str(contributor_entity["entity_id"])
                if (
                    contributor_entity["entity_type"] != expected_type
                    or not isinstance(anchor_edge, str)
                    or not isinstance(candidate_edge, str)
                    or _EDGE_ID.fullmatch(anchor_edge) is None
                    or _EDGE_ID.fullmatch(candidate_edge) is None
                    or anchor_edge == candidate_edge
                    or contributor_id in contributor_ids
                    or anchor_edge in evidence_edges
                    or candidate_edge in evidence_edges
                ):
                    raise SmokeFailure("graph recommendation contributor contract failed")
                contributor_ids.add(contributor_id)
                evidence_edges.update((anchor_edge, candidate_edge))
            score += weight * min(len(contributors) + additional, cap)
        if graph_score != score:
            raise SmokeFailure("graph recommendation score contract failed")
        validated_items.append(item)
    return validated_items


def _assert_graph_paths_contract(
    paths: Mapping[str, Any],
    *,
    expected_digest: str,
    source_entity_id: str,
    target_entity_id: str,
    discovered_entity_ids: tuple[str, str, str],
    discovered_edge_ids: tuple[str, str],
) -> list[Mapping[str, Any]]:
    _assert_graph_binding(paths, expected_digest)
    if set(paths) != _GRAPH_BINDING_KEYS | {
        "source_entity_id",
        "target_entity_id",
        "paths",
        "incomplete",
    }:
        raise SmokeFailure("graph paths response contract failed")
    path_items = paths.get("paths")
    if (
        paths.get("source_entity_id") != source_entity_id
        or paths.get("target_entity_id") != target_entity_id
        or not isinstance(paths.get("incomplete"), bool)
        or not isinstance(path_items, list)
        or not 1 <= len(path_items) <= 20
    ):
        raise SmokeFailure("graph paths endpoint contract failed")

    identities: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    validated_items: list[Mapping[str, Any]] = []
    for path_item in path_items:
        if not isinstance(path_item, dict) or set(path_item) != {"entities", "edges"}:
            raise SmokeFailure("graph path item contract failed")
        entities = path_item.get("entities")
        edges = path_item.get("edges")
        if (
            not isinstance(entities, list)
            or not isinstance(edges, list)
            or len(entities) != 3
            or len(edges) != 2
        ):
            raise SmokeFailure("graph path shape contract failed")
        entity_ids = [
            str(_assert_public_graph_entity(item, expected_digest)["entity_id"])
            for item in entities
        ]
        path_edge_ids = [
            str(_assert_public_graph_edge(item, expected_digest)["edge_id"]) for item in edges
        ]
        if (
            entity_ids[0] != source_entity_id
            or entity_ids[-1] != target_entity_id
            or len(set(entity_ids)) != len(entity_ids)
            or len(set(path_edge_ids)) != len(path_edge_ids)
            or any(
                {edge["subject_entity_id"], edge["object_entity_id"]}
                != {entity_ids[index], entity_ids[index + 1]}
                for index, edge in enumerate(edges)
            )
        ):
            raise SmokeFailure("graph path continuity contract failed")
        identity = (tuple(entity_ids), tuple(path_edge_ids))
        if identity in identities:
            raise SmokeFailure("graph paths returned duplicates")
        identities.add(identity)
        validated_items.append(path_item)
    if (discovered_entity_ids, discovered_edge_ids) not in identities:
        raise SmokeFailure("graph paths omitted the discovered two-edge path")
    return validated_items


def _assert_graph_explanation_contract(
    explanation: Mapping[str, Any],
    *,
    expected_digest: str,
    expected_entity_ids: tuple[str, str, str],
    expected_edge_ids: tuple[str, str],
) -> None:
    _assert_graph_binding(explanation, expected_digest)
    if set(explanation) != _GRAPH_BINDING_KEYS | {
        "answer_markdown",
        "citation_ids",
        "citations",
        "path_entity_ids",
        "path_edge_ids",
    }:
        raise SmokeFailure("graph explanation response contract failed")
    citation_ids = explanation.get("citation_ids")
    citations = explanation.get("citations")
    answer_markdown = explanation.get("answer_markdown")
    if (
        explanation.get("path_entity_ids") != list(expected_entity_ids)
        or explanation.get("path_edge_ids") != list(expected_edge_ids)
        or not isinstance(citation_ids, list)
        or not 1 <= len(citation_ids) <= 11
        or len(set(citation_ids)) != len(citation_ids)
        or not isinstance(citations, list)
        or len(citations) != len(citation_ids)
        or not isinstance(answer_markdown, str)
        or not answer_markdown.strip()
        or citation_ids != [item.get("citation_id") for item in citations if isinstance(item, dict)]
        or _INLINE_CITATION.findall(answer_markdown) != citation_ids
    ):
        raise SmokeFailure("graph explanation citation contract failed")

    graph_edge_ids: list[str] = []
    graph_citation_index = 0
    for citation in citations:
        if not isinstance(citation, dict):
            raise SmokeFailure("graph explanation citation schema failed")
        source_kind = citation.get("source_kind")
        if source_kind == "graph_edge":
            if set(citation) != {
                "citation_id",
                "source_kind",
                "edge_id",
                "predicate",
                "subject_entity_id",
                "subject_label",
                "object_entity_id",
                "object_label",
                "source_movie_id",
                "source_field",
                "source_value_sha256",
            }:
                raise SmokeFailure("graph explanation edge citation contract failed")
            edge_id = citation.get("edge_id")
            predicate = citation.get("predicate")
            subject = citation.get("subject_entity_id")
            object_ = citation.get("object_entity_id")
            if (
                not isinstance(edge_id, str)
                or _EDGE_ID.fullmatch(edge_id) is None
                or citation.get("citation_id") != f"graph:{edge_id}"
                or predicate not in _GRAPH_PREDICATE_FIELDS
                or not _valid_graph_entity_id(subject)
                or not _valid_graph_entity_id(object_)
                or (_graph_entity_type(subject), _graph_entity_type(object_))
                != _GRAPH_PREDICATE_ENDPOINT_TYPES[predicate]
                or citation.get("source_field") != _GRAPH_PREDICATE_FIELDS[predicate]
                or not isinstance(citation.get("subject_label"), str)
                or not citation["subject_label"]
                or not isinstance(citation.get("object_label"), str)
                or not citation["object_label"]
                or citation.get("source_movie_id")
                != (
                    str(subject if str(subject).startswith("movie:") else object_).removeprefix(
                        "movie:"
                    )
                )
                or not isinstance(citation.get("source_value_sha256"), str)
                or _SHA256.fullmatch(citation["source_value_sha256"]) is None
                or graph_citation_index >= len(expected_edge_ids)
                or {subject, object_}
                != {
                    expected_entity_ids[graph_citation_index],
                    expected_entity_ids[graph_citation_index + 1],
                }
            ):
                raise SmokeFailure("graph explanation edge citation contract failed")
            graph_edge_ids.append(edge_id)
            graph_citation_index += 1
        elif source_kind in {"movie_metadata", "pdf_page"}:
            if set(citation) != {
                "citation_id",
                "source_kind",
                "movie_id",
                "page_number",
                "source_filename",
            }:
                raise SmokeFailure("graph explanation passage citation contract failed")
            movie_id = citation.get("movie_id")
            if source_kind == "movie_metadata":
                valid_passage = (
                    _valid_movie_id(movie_id)
                    and citation.get("citation_id") == f"metadata:{movie_id}"
                    and citation.get("page_number") is None
                    and citation.get("source_filename") is None
                )
            else:
                valid_passage = _valid_pdf_citation_binding(
                    citation.get("citation_id"),
                    movie_id,
                    citation.get("page_number"),
                    citation.get("source_filename"),
                )
            if not valid_passage:
                raise SmokeFailure("graph explanation passage citation contract failed")
        else:
            raise SmokeFailure("graph explanation citation schema failed")
    if graph_edge_ids != list(expected_edge_ids):
        raise SmokeFailure("graph explanation edge order contract failed")


def _run_graph_product_gate(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    timeout: float,
    session_cookie: str,
    expected_digest: str,
    checks: dict[str, bool | int],
) -> None:
    movie_search = _graph_search(opener, base_url, "醉拳", timeout, session_cookie, expected_digest)
    movie_item = _select_exact_search_item(movie_search, "醉拳", "exact_source_label")
    movie = _assert_public_graph_entity(movie_item["entity"], expected_digest)
    movie_id = str(movie["entity_id"])
    detail = _graph_json(
        opener,
        base_url,
        "GET",
        "/api/graph/entities/" + urllib.parse.quote(movie_id, safe=":%"),
        timeout,
        session_cookie,
        expected_digest,
    )
    if set(detail) != _GRAPH_BINDING_KEYS | {"entity"}:
        raise SmokeFailure("graph entity detail contract failed")
    detail_entity = _assert_public_graph_entity(detail["entity"], expected_digest)
    if detail_entity != movie or detail_entity.get("poster_url") != "/api/posters/1978_ZQ_001":
        raise SmokeFailure("governed movie detail identity failed")
    _assert_expected_posters(
        base_url,
        (movie_id.removeprefix("movie:"),),
        timeout,
        session_cookie,
    )
    checks["graph_available_poster"] = True
    checks["graph_exact_movie"] = True

    person_search = _graph_search(
        opener, base_url, "袁和平", timeout, session_cookie, expected_digest
    )
    person_item = _select_exact_search_item(person_search, "袁和平", "exact_source_label")
    person = _assert_public_graph_entity(person_item["entity"], expected_digest)
    person_id = str(person["entity_id"])
    if _PERSON_ENTITY_ID.fullmatch(person_id) is None:
        raise SmokeFailure("governed person identity is invalid")
    person_detail = _graph_json(
        opener,
        base_url,
        "GET",
        "/api/graph/entities/" + urllib.parse.quote(person_id, safe=":"),
        timeout,
        session_cookie,
        expected_digest,
    )
    if set(person_detail) != _GRAPH_BINDING_KEYS | {"entity"}:
        raise SmokeFailure("graph person detail contract failed")
    if _assert_public_graph_entity(person_detail["entity"], expected_digest) != person:
        raise SmokeFailure("governed person detail identity failed")
    checks["graph_person_name_only"] = True

    first_groups = _graph_neighborhood_pages(
        opener,
        base_url,
        timeout,
        session_cookie,
        expected_digest,
        origin=movie_id,
        expanded=movie_id,
        entity_ids=[movie_id],
        edge_ids=[],
    )
    first_edges = [
        edge
        for group in first_groups
        if group["entity"]["entity_id"] == person_id
        for edge in group["edges"]
        if edge["predicate"] == "DIRECTED_BY"
    ]
    if len(first_edges) != 1:
        raise SmokeFailure("governed director relationship was not unique")
    edge1 = str(first_edges[0]["edge_id"])
    second_groups = _graph_neighborhood_pages(
        opener,
        base_url,
        timeout,
        session_cookie,
        expected_digest,
        origin=movie_id,
        expanded=person_id,
        entity_ids=[movie_id, person_id],
        edge_ids=[edge1],
    )
    second_options = sorted(
        (
            str(group["entity"]["entity_id"]),
            str(edge["edge_id"]),
        )
        for group in second_groups
        if group["entity"]["entity_type"] == "movie" and group["entity"]["entity_id"] != movie_id
        for edge in group["edges"]
    )
    if not second_options:
        raise SmokeFailure("governed second movie relationship is missing")
    second_movie_id, edge2 = second_options[0]
    third_groups = _graph_neighborhood_pages(
        opener,
        base_url,
        timeout,
        session_cookie,
        expected_digest,
        origin=movie_id,
        expanded=second_movie_id,
        entity_ids=[movie_id, person_id, second_movie_id],
        edge_ids=[edge1, edge2],
    )
    third_options = sorted(
        (str(group["entity"]["entity_id"]), str(edge["edge_id"]))
        for group in third_groups
        if group["entity"]["entity_id"] not in {movie_id, person_id, second_movie_id}
        for edge in group["edges"]
    )
    if not third_options:
        raise SmokeFailure("governed three-edge path is missing")
    third_entity_id, edge3 = third_options[0]
    fourth = _request(
        opener,
        base_url,
        "POST",
        "/api/graph/neighborhood",
        payload={
            "origin_entity_id": movie_id,
            "expanded_entity_id": third_entity_id,
            "path": {
                "entity_ids": [movie_id, person_id, second_movie_id, third_entity_id],
                "edge_ids": [edge1, edge2, edge3],
            },
            "predicates": ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
            "page_size": 30,
            "cursor": None,
        },
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    _assert_graph_error(
        fourth,
        422,
        "invalid graph request",
        binding=True,
        expected_projection_digest=expected_digest,
    )
    checks["graph_three_hop_and_fourth_rejected"] = True

    paths = _graph_json(
        opener,
        base_url,
        "POST",
        "/api/graph/paths",
        timeout,
        session_cookie,
        expected_digest,
        payload={
            "source_entity_id": movie_id,
            "target_entity_id": second_movie_id,
            "max_depth": 3,
            "max_paths": 20,
        },
    )
    _assert_graph_paths_contract(
        paths,
        expected_digest=expected_digest,
        source_entity_id=movie_id,
        target_entity_id=second_movie_id,
        discovered_entity_ids=(movie_id, person_id, second_movie_id),
        discovered_edge_ids=(edge1, edge2),
    )
    checks["graph_paths"] = True

    recommendation_body = {
        "anchor_entity_id": movie_id,
        "path": None,
        "required_entity_ids": [],
        "release_year_min": None,
        "release_year_max": None,
        "data_tiers": [],
        "preference": "",
        "limit": 8,
        "excluded_movie_entity_ids": [],
    }
    recommendation_values = [
        _graph_json(
            opener,
            base_url,
            "POST",
            "/api/graph/recommendations",
            timeout,
            session_cookie,
            expected_digest,
            payload=recommendation_body,
        )
        for _ in range(2)
    ]
    if recommendation_values[0] != recommendation_values[1]:
        raise SmokeFailure("graph recommendations are not deterministic")
    recommendations = recommendation_values[0]
    _assert_graph_recommendation_contract(
        recommendations,
        expected_digest=expected_digest,
        anchor_entity_id=movie_id,
        limit=8,
    )
    checks["graph_recommendations_deterministic"] = True

    collision = _graph_search(
        opener, base_url, "白发魔女传", timeout, session_cookie, expected_digest
    )
    exact_collision = [item for item in collision["items"] if item["match_kind"] == "query_key"]
    if (
        len(exact_collision) != 2
        or {item["entity"]["entity_id"] for item in exact_collision}
        != {"movie:1980_BFMNC_001", "movie:1993_BFMNC_001"}
        or any(
            item["entity"]["canonical_label"] != "白髮魔女傳"
            or item["simplified_collision"] is not True
            for item in exact_collision
        )
    ):
        raise SmokeFailure("simplified graph alias collision contract failed")
    checks["graph_simplified_collision"] = True

    explanation = _graph_json(
        opener,
        base_url,
        "POST",
        "/api/graph/explain",
        timeout,
        session_cookie,
        expected_digest,
        payload={
            "question": "醉拳與這部電影透過袁和平有什麼受管治關係？",
            "path_entity_ids": [movie_id, person_id, second_movie_id],
            "path_edge_ids": [edge1, edge2],
        },
    )
    _assert_graph_explanation_contract(
        explanation,
        expected_digest=expected_digest,
        expected_entity_ids=(movie_id, person_id, second_movie_id),
        expected_edge_ids=(edge1, edge2),
    )
    checks["graph_explanation_ordered"] = True

    unavailable_search = _graph_search(
        opener, base_url, "滿天星斗", timeout, session_cookie, expected_digest
    )
    unavailable_item = _select_exact_search_item(
        unavailable_search, "滿天星斗", "exact_source_label"
    )
    unavailable_entity = _assert_public_graph_entity(unavailable_item["entity"], expected_digest)
    unavailable_id = str(unavailable_entity["entity_id"])
    if unavailable_entity.get("poster_url") is not None:
        raise SmokeFailure("unavailable graph poster state is invalid")
    unavailable_poster = _request(
        opener,
        base_url,
        "GET",
        "/api/posters/" + urllib.parse.quote(unavailable_id.removeprefix("movie:"), safe=""),
        headers={"Cookie": session_cookie},
        timeout=timeout,
    )
    if (
        unavailable_poster.status != 404
        or unavailable_poster.json() != {"detail": "poster not found"}
        or "location" in unavailable_poster.headers
    ):
        raise SmokeFailure("unavailable graph poster endpoint contract failed")
    checks["graph_unavailable_poster"] = True


def _chat(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    question: str,
    timeout: float,
    history: list[dict[str, object]] | None = None,
    *,
    session_cookie: str = "",
) -> Mapping[str, Any]:
    result = _request(
        opener,
        base_url,
        "POST",
        "/api/chat",
        payload={"question": question, "history": history or []},
        headers={"Cookie": session_cookie} if session_cookie else None,
        timeout=timeout,
    )
    if result.status != 200:
        raise SmokeFailure("authenticated chat request failed")
    value = result.json()
    if not isinstance(value, Mapping):
        raise SmokeFailure("chat response is not an object")
    if not isinstance(value.get("answer_markdown"), str) or not value["answer_markdown"].strip():
        raise SmokeFailure("chat answer is empty")
    if _REFUSAL_LANGUAGE.search(value["answer_markdown"]):
        raise SmokeFailure("chat answer contains refusal language")
    _assert_ordered_citation_card_equality(value)
    _assert_returned_posters(base_url, value, timeout, session_cookie)
    return value


def _valid_movie_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _MOVIE_ID.fullmatch(value) is not None


def _valid_pdf_citation_binding(
    citation_id: object,
    movie_id: object,
    page_number: object,
    source_filename: object,
) -> bool:
    if (
        not isinstance(citation_id, str)
        or not _valid_movie_id(movie_id)
        or not isinstance(page_number, int)
        or isinstance(page_number, bool)
        or not isinstance(source_filename, str)
    ):
        return False
    match = _PDF_CITATION_ID.fullmatch(citation_id)
    if match is None:
        return False
    authority = _PDF_AUTHORITIES.get(match.group(1))
    return (
        authority is not None
        and page_number == int(match.group(2))
        and movie_id == authority[0]
        and source_filename == authority[1]
    )


def _assert_ordered_citation_card_equality(answer: Mapping[str, Any]) -> None:
    citations = answer.get("citations")
    movies = answer.get("movies")
    answer_markdown = answer.get("answer_markdown")
    if (
        not isinstance(citations, list)
        or not isinstance(movies, list)
        or not isinstance(answer_markdown, str)
        or not citations
        or not movies
    ):
        raise SmokeFailure("ordered citation/card evidence is missing")
    citation_movie_ids: list[str] = []
    citation_ids: list[str] = []
    titles_by_movie: dict[str, str] = {}
    card_movie_ids: list[str] = []
    for citation in citations:
        if not isinstance(citation, dict) or set(citation) != _CITATION_KEYS:
            raise SmokeFailure("grounded answer contract failed")
        citation_id = citation.get("citation_id")
        movie_id = citation.get("movie_id")
        movie_title = citation.get("movie_title")
        source_kind = citation.get("source_kind")
        page_number = citation.get("page_number")
        source_filename = citation.get("source_filename")
        excerpt = citation.get("excerpt")
        if (
            not isinstance(citation_id, str)
            or not citation_id
            or not _valid_movie_id(movie_id)
            or not isinstance(movie_title, str)
            or not movie_title
            or not isinstance(excerpt, str)
            or not excerpt
            or source_kind not in {"movie_metadata", "pdf_page"}
            or (
                source_kind == "movie_metadata"
                and (
                    citation_id != f"metadata:{movie_id}"
                    or page_number is not None
                    or source_filename is not None
                )
            )
            or (
                source_kind == "pdf_page"
                and not _valid_pdf_citation_binding(
                    citation_id,
                    movie_id,
                    page_number,
                    source_filename,
                )
            )
        ):
            raise SmokeFailure("grounded answer contract failed")
        if movie_id in titles_by_movie and titles_by_movie[movie_id] != movie_title:
            raise SmokeFailure("grounded answer contract failed")
        titles_by_movie[movie_id] = movie_title
        citation_ids.append(citation_id)
        citation_movie_ids.append(movie_id)
    for movie in movies:
        if not isinstance(movie, dict):
            raise SmokeFailure("grounded answer contract failed")
        movie_id = movie.get("movie_id")
        chinese_title = movie.get("chinese_title")
        if (
            not _valid_movie_id(movie_id)
            or not isinstance(chinese_title, str)
            or not chinese_title
            or titles_by_movie.get(movie_id) != chinese_title
        ):
            raise SmokeFailure("grounded answer contract failed")
        card_movie_ids.append(movie_id)
    inline_ids = _INLINE_CITATION.findall(answer_markdown)
    if (
        len(set(citation_ids)) != len(citation_ids)
        or list(dict.fromkeys(inline_ids)) != citation_ids
    ):
        raise SmokeFailure("grounded answer contract failed")
    if (
        len(set(card_movie_ids)) != len(card_movie_ids)
        or list(dict.fromkeys(citation_movie_ids)) != card_movie_ids
    ):
        raise SmokeFailure("ordered citation/card equality failed")


def _assert_returned_posters(
    base_url: str,
    answer: Mapping[str, Any],
    timeout: float,
    session_cookie: str,
) -> None:
    movies = answer.get("movies")
    if not isinstance(movies, list):  # guarded by ordered equality; retained fail-closed
        raise SmokeFailure("returned movie cards are invalid")
    poster_paths: list[str] = []
    expected_available: list[bool] = []
    for movie in movies:
        if not isinstance(movie, dict):
            raise SmokeFailure("returned movie card is invalid")
        movie_id = movie.get("movie_id")
        poster_url = movie.get("poster_url")
        if not _valid_movie_id(movie_id):
            raise SmokeFailure("returned movie card is invalid")
        expected_url = f"/api/posters/{urllib.parse.quote(movie_id, safe='')}"
        if poster_url is not None and poster_url != expected_url:
            raise SmokeFailure("returned poster URL is invalid")
        poster_paths.append(expected_url)
        expected_available.append(poster_url is not None)
    results = _parallel_mobile_poster_requests(base_url, poster_paths, timeout, session_cookie)
    for available, result in zip(expected_available, results, strict=True):
        if available:
            _assert_webp_response(result)
        elif result.status != 404:
            raise SmokeFailure("null poster endpoint was not absent")


def _parallel_mobile_poster_requests(
    base_url: str,
    poster_paths: list[str],
    timeout: float,
    session_cookie: str,
) -> list[HttpResult]:
    if not poster_paths:
        return []
    if not session_cookie:
        raise SmokeFailure("demo session cookie is invalid")

    def fetch(path: str) -> HttpResult:
        opener = _no_redirect_opener()
        result = _request(
            opener,
            base_url,
            "GET",
            path,
            headers={"Cookie": session_cookie, "User-Agent": _IPHONE_USER_AGENT},
            timeout=timeout,
            max_body_bytes=_POSTER_RESPONSE_BODY_LIMIT,
        )
        if 300 <= result.status < 400:
            raise SmokeFailure("poster redirect is forbidden")
        return result

    with ThreadPoolExecutor(max_workers=min(5, len(poster_paths))) as executor:
        return list(executor.map(fetch, poster_paths))


def _assert_null_poster_card(answer: Mapping[str, Any], movie_id: str) -> None:
    movies = answer.get("movies")
    if (
        not isinstance(movies, list)
        or len(movies) != 1
        or not isinstance(movies[0], dict)
        or movies[0].get("movie_id") != movie_id
        or movies[0].get("poster_url") is not None
    ):
        raise SmokeFailure("known unavailable poster card is invalid")


def _movie_cards(answer: Mapping[str, Any]) -> list[dict[str, Any]]:
    movies = answer.get("movies")
    if not isinstance(movies, list) or not movies:
        raise SmokeFailure("recommendation movie cards are missing")
    cards: list[dict[str, Any]] = []
    movie_ids: set[str] = set()
    for movie in movies:
        if not isinstance(movie, dict):
            raise SmokeFailure("recommendation movie card is invalid")
        movie_id = movie.get("movie_id")
        genre = movie.get("genre")
        tier = movie.get("tier")
        poster_url = movie.get("poster_url")
        if (
            not _valid_movie_id(movie_id)
            or movie_id in movie_ids
            or not isinstance(genre, str)
            or not genre
            or tier not in {"S", "A", "B"}
            or (
                poster_url is not None
                and poster_url != f"/api/posters/{urllib.parse.quote(movie_id, safe='')}"
            )
        ):
            raise SmokeFailure("recommendation movie card is invalid")
        movie_ids.add(movie_id)
        cards.append(movie)
    citations = answer.get("citations")
    if not isinstance(citations, list):
        raise SmokeFailure("recommendation citation/card evidence is missing")
    citation_movie_ids = [
        citation.get("movie_id") if isinstance(citation, dict) else None for citation in citations
    ]
    if citation_movie_ids != [card["movie_id"] for card in cards]:
        raise SmokeFailure("recommendation citation/card equality failed")
    return cards


def _assert_structured_recommendation(
    answer: Mapping[str, Any],
) -> list[dict[str, Any]]:
    cards = _movie_cards(answer)
    citations = answer.get("citations")
    answer_markdown = answer.get("answer_markdown")
    if not isinstance(citations, list) or not isinstance(answer_markdown, str):
        raise SmokeFailure("structured recommendation answer contract failed")
    lines = [line.strip() for line in answer_markdown.splitlines() if line.strip()]
    if len(lines) != len(cards) or len(citations) != len(cards):
        raise SmokeFailure("structured recommendation answer contract failed")
    for line, citation, card in zip(lines, citations, cards, strict=True):
        if not isinstance(citation, dict):  # guarded by grounded validation
            raise SmokeFailure("structured recommendation answer contract failed")
        movie_id = card["movie_id"]
        chinese_title = card.get("chinese_title")
        expected_citation = f"metadata:{movie_id}"
        if (
            not isinstance(chinese_title, str)
            or not chinese_title
            or f"《{chinese_title}》" not in line
            or _INLINE_CITATION.findall(line) != [expected_citation]
            or citation.get("citation_id") != expected_citation
            or citation.get("movie_id") != movie_id
            or citation.get("movie_title") != chinese_title
            or citation.get("source_kind") != "movie_metadata"
            or citation.get("page_number") is not None
            or citation.get("source_filename") is not None
        ):
            raise SmokeFailure("structured recommendation answer contract failed")
    return cards


def _assert_person_recommendation(
    answer: Mapping[str, Any],
    *,
    expected_count: int,
    failure_message: str,
    required_genre: str | None = None,
    allow_director: bool = False,
) -> list[dict[str, Any]]:
    cards = _assert_structured_recommendation(answer)
    if len(cards) != expected_count:
        raise SmokeFailure(failure_message)
    for card in cards:
        cast_value = card.get("cast")
        cast_credits = (
            {credit.strip() for credit in _CREDIT_SEPARATOR.split(cast_value) if credit.strip()}
            if isinstance(cast_value, str)
            else set()
        )
        director_value = card.get("director")
        director_credits = (
            {credit.strip() for credit in _CREDIT_SEPARATOR.split(director_value) if credit.strip()}
            if isinstance(director_value, str)
            else set()
        )
        person_matches = _CANONICAL_CHOW_NAME in cast_credits or (
            allow_director and _CANONICAL_CHOW_NAME in director_credits
        )
        if not person_matches or (
            required_genre is not None and not _card_has_genre(card, required_genre)
        ):
            raise SmokeFailure(failure_message)
    return cards


def _assert_known_metadata_answer(answer: Mapping[str, Any]) -> None:
    answer_markdown = answer.get("answer_markdown")
    movies = answer.get("movies")
    answer_prose = (
        _INLINE_CITATION.sub("", answer_markdown) if isinstance(answer_markdown, str) else ""
    )
    if (
        not isinstance(answer_markdown, str)
        or re.search(r"(?<![0-9])1978(?![0-9])", answer_prose) is None
        or "袁和平" not in answer_prose
        or not isinstance(movies, list)
        or len(movies) != 1
        or not isinstance(movies[0], dict)
        or movies[0].get("movie_id") != "1978_ZQ_001"
        or movies[0].get("release_date") != "1978-10-05"
        or movies[0].get("director") != "袁和平"
    ):
        raise SmokeFailure("known metadata answer contract failed")


def _assert_citation(
    answer: Mapping[str, Any], citation_id: str, movie_id: str, source_kind: str
) -> None:
    citations = answer.get("citations")
    if not isinstance(citations, list):
        raise SmokeFailure("chat citations are missing")
    match = next(
        (
            item
            for item in citations
            if isinstance(item, dict) and item.get("citation_id") == citation_id
        ),
        None,
    )
    if (
        match is None
        or match.get("movie_id") != movie_id
        or match.get("source_kind") != source_kind
        or (source_kind == "movie_metadata" and match.get("page_number") is not None)
    ):
        raise SmokeFailure("expected citation was not returned")


def _assert_citation_prefix(answer: Mapping[str, Any], prefix: str, movie_id: str) -> None:
    citations = answer.get("citations")
    if not isinstance(citations, list):
        raise SmokeFailure("chat citations are missing")
    matches = [
        item
        for item in citations
        if isinstance(item, dict)
        and isinstance(item.get("citation_id"), str)
        and item["citation_id"].startswith(prefix)
        and item.get("movie_id") == movie_id
        and item.get("source_kind") == "pdf_page"
        and isinstance(item.get("page_number"), int)
        and not isinstance(item.get("page_number"), bool)
        and item["page_number"] > 0
    ]
    if not matches:
        raise SmokeFailure("expected page-addressed PDF citation was not returned")


def _assert_webp_response(result: HttpResult) -> None:
    content_type = result.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    cache_directives = {
        directive.strip().lower()
        for directive in result.headers.get("cache-control", "").split(",")
        if directive.strip()
    }
    rights_status = result.headers.get("x-rag-rights-status", "")
    if (
        result.status != 200
        or content_type != "image/webp"
        or not 12 <= len(result.body) <= _POSTER_RESPONSE_BODY_LIMIT
        or result.body[:4] != b"RIFF"
        or result.body[8:12] != b"WEBP"
        or cache_directives != {"private", "no-store"}
        or rights_status != "unknown"
    ):
        raise SmokeFailure("returned poster proxy contract failed")


def _assert_expected_posters(
    base_url: str,
    movie_ids: tuple[str, ...],
    timeout: float,
    session_cookie: str,
) -> None:
    if any(not _valid_movie_id(movie_id) for movie_id in movie_ids):
        raise SmokeFailure("poster expectation movie ID is invalid")
    paths = [f"/api/posters/{urllib.parse.quote(movie_id, safe='')}" for movie_id in movie_ids]
    results = _parallel_mobile_poster_requests(base_url, paths, timeout, session_cookie)
    for movie_id, result in zip(movie_ids, results, strict=True):
        expected = _EXPECTED_POSTERS.get(movie_id)
        if expected is None:
            raise SmokeFailure("poster expectation is missing")
        _assert_webp_response(result)
        rights_status = result.headers.get("x-rag-rights-status", "")
        if (
            len(result.body) != expected["size"]
            or hashlib.sha256(result.body).hexdigest() != expected["sha256"]
            or rights_status != expected["rights_status"]
        ):
            raise SmokeFailure("poster proxy contract failed")


def _validated_base_url(raw: str) -> str:
    parsed = urllib.parse.urlsplit(raw.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise SmokeFailure(
            "base URL must be an origin without credentials, path, query, or fragment"
        )
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise SmokeFailure("non-local live smoke requires HTTPS")
    return raw.strip().rstrip("/")


def _empty_checks() -> dict[str, bool | int]:
    return {
        "authenticated_config": False,
        "comedy_exact_three": False,
        "deep_aces_go_places": False,
        "deep_drunken_master": False,
        "followup_inherits_comedy_and_excludes_prior": False,
        "general_relevance_movie_cases": 0,
        "general_relevance_ood_cases": 0,
        "incorrect_access_code_rejected": False,
        "login": False,
        "logout": False,
        "metadata_answer": False,
        "known_unavailable_poster": False,
        "known_unavailable_poster_card": False,
        "poster_aces_go_places": False,
        "poster_drunken_master": False,
        "person_and_genre_exact_three": False,
        "person_followup_excludes_prior": False,
        "person_simplified_exact_three": False,
        "person_simplified_default_five": False,
        "person_traditional_exact_three": False,
        "person_traditional_default_five": False,
        "returned_posters": False,
        "out_of_domain_rejected": False,
        "post_logout_chat_rejected": False,
        "post_logout_config_rejected": False,
        "public_health": False,
        "s_tier_only_excludes_b_tier": False,
        "tampered_session_cookie_rejected": False,
        "unauthenticated_chat_rejected": False,
        "unauthenticated_poster_rejected": False,
    }


def _encoded_report(report: Mapping[str, object]) -> str:
    return json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _atomic_write(path: Path, content: str) -> None:
    destination = path.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(raw_temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
