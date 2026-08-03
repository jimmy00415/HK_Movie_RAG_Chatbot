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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_REFUSAL_LANGUAGE = re.compile(
    r"(?:目前沒有足夠的檢索證據|目前只有結構化電影資料|"
    r"不能提供沒有深度文檔支持的分析|抱歉|無法(?:回答|推薦|提供)|"
    r"\b(?:i (?:am )?unable to|i cannot|i can't|cannot|unable to)\b)",
    re.IGNORECASE,
)
_KNOWN_UNAVAILABLE_MOVIE_ID = "1970_MTXD_001"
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


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Mapping[str, Any]:
        try:
            value = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SmokeFailure("response is not valid UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise SmokeFailure("response JSON is not an object")
        return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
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
        if not 0 < args.timeout_seconds <= 120:
            raise SmokeFailure("timeout must be between 0 and 120 seconds")
        _execute(report["base_url"], access_code, args.timeout_seconds, checks)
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


def _execute(base_url: object, access_code: str, timeout: float, checks: dict[str, bool]) -> None:
    if not isinstance(base_url, str):  # pragma: no cover - constructed locally
        raise SmokeFailure("base URL is invalid")
    public = urllib.request.build_opener()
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

    cookies = http.cookiejar.CookieJar()
    authenticated = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    login = _request(
        authenticated,
        base_url,
        "POST",
        "/api/session",
        payload={"access_code": access_code},
        timeout=timeout,
    )
    if login.status != 204 or not list(cookies):
        raise SmokeFailure("demo login failed")
    checks["login"] = True

    config = _request(authenticated, base_url, "GET", "/api/config", timeout=timeout)
    _assert_config(config)
    checks["authenticated_config"] = True

    metadata = _chat(authenticated, base_url, "醉拳是哪一年上映，導演是誰？", timeout)
    _assert_citation(metadata, "metadata:1978_ZQ_001", "1978_ZQ_001", "movie_metadata")
    checks["metadata_answer"] = True

    unavailable = _chat(
        authenticated,
        base_url,
        "《滿天星斗》是哪一年上映，導演是誰？",
        timeout,
    )
    _assert_citation(
        unavailable,
        f"metadata:{_KNOWN_UNAVAILABLE_MOVIE_ID}",
        _KNOWN_UNAVAILABLE_MOVIE_ID,
        "movie_metadata",
    )
    _assert_null_poster_card(unavailable, _KNOWN_UNAVAILABLE_MOVIE_ID)
    checks["known_unavailable_poster_card"] = True
    _assert_missing_poster(
        authenticated,
        base_url,
        _KNOWN_UNAVAILABLE_MOVIE_ID,
        timeout,
    )
    checks["known_unavailable_poster"] = True

    drunken = _chat(
        authenticated,
        base_url,
        "《醉拳》的動作美學如何結合喜劇節奏？",
        timeout,
    )
    _assert_citation_prefix(
        drunken,
        "pdf:drunken-master-deep-analysis-v1:p",
        "1978_ZQ_001",
    )
    checks["deep_drunken_master"] = True

    aces = _chat(
        authenticated,
        base_url,
        "《最佳拍檔》的都市動作與喜劇風格有何特色？",
        timeout,
    )
    _assert_citation_prefix(
        aces,
        "pdf:aces-go-places-deep-analysis-v1:p",
        "1982_ZJPD_001",
    )
    checks["deep_aces_go_places"] = True

    comedy = _chat(authenticated, base_url, "請推薦三部喜劇電影。", timeout)
    comedy_cards = _movie_cards(comedy)
    if len(comedy_cards) != 3 or any("喜劇" not in card["genre"] for card in comedy_cards):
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
    )
    followup_cards = _movie_cards(followup)
    followup_ids = {card["movie_id"] for card in followup_cards}
    if (
        len(followup_cards) != 3
        or any("喜劇" not in card["genre"] for card in followup_cards)
        or comedy_ids.intersection(followup_ids)
    ):
        raise SmokeFailure("history follow-up contract failed")
    checks["followup_inherits_comedy_and_excludes_prior"] = True

    s_tier = _chat(authenticated, base_url, "只推薦 S 級電影三部。", timeout)
    s_tier_cards = _movie_cards(s_tier)
    if (
        len(s_tier_cards) != 3
        or any(card["tier"] != "S" for card in s_tier_cards)
        or any(card["movie_id"] == "2016_SFB_001" for card in s_tier_cards)
    ):
        raise SmokeFailure("S-tier recommendation contract failed")
    checks["s_tier_only_excludes_b_tier"] = True
    checks["returned_posters"] = True

    _assert_poster(authenticated, base_url, "1978_ZQ_001", timeout)
    checks["poster_drunken_master"] = True
    _assert_poster(authenticated, base_url, "1982_ZJPD_001", timeout)
    checks["poster_aces_go_places"] = True

    logout = _request(authenticated, base_url, "DELETE", "/api/session", timeout=timeout)
    if logout.status != 204:
        raise SmokeFailure("demo logout failed")
    checks["logout"] = True
    post_logout_config = _request(authenticated, base_url, "GET", "/api/config", timeout=timeout)
    if post_logout_config.status != 401:
        raise SmokeFailure("logout did not revoke config access")
    checks["post_logout_config_rejected"] = True
    post_logout_chat = _request(
        authenticated,
        base_url,
        "POST",
        "/api/chat",
        payload={"question": "醉拳是哪一年上映？"},
        timeout=timeout,
    )
    if post_logout_chat.status != 401:
        raise SmokeFailure("logout did not revoke chat access")
    checks["post_logout_chat_rejected"] = True


def _request(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    method: str,
    path: str,
    *,
    payload: Mapping[str, object] | None = None,
    timeout: float,
) -> HttpResult:
    body = None
    headers = {"Accept": "application/json", "User-Agent": "hk-rag-live-smoke/1"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        urllib.parse.urljoin(f"{base_url}/", path.lstrip("/")),
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return HttpResult(
                response.status,
                _casefolded_headers(response.headers),
                response.read(),
            )
    except urllib.error.HTTPError as exc:
        return HttpResult(exc.code, _casefolded_headers(exc.headers), exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SmokeFailure(f"HTTP request failed: {method} {path}") from exc


def _casefolded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {name.casefold(): value for name, value in headers.items()}


def _assert_config(result: HttpResult) -> None:
    if result.status != 200:
        raise SmokeFailure("authenticated config request failed")
    value = result.json()
    if (
        value.get("access_mode") != "restricted_demo"
        or value.get("rag_release_id") != "v1.2-demo"
        or value.get("status") != "active"
        or value.get("embedding_model") != "gemini-embedding-2"
        or value.get("embedding_dimension") != 768
        or value.get("generation_model") != "gemini-3.5-flash-lite"
        or value.get("counts") != _EXPECTED_COUNTS
        or value.get("facets") != _EXPECTED_FACETS
    ):
        raise SmokeFailure("deployed config does not match the release contract")


def _chat(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    question: str,
    timeout: float,
    history: list[dict[str, object]] | None = None,
) -> Mapping[str, Any]:
    result = _request(
        opener,
        base_url,
        "POST",
        "/api/chat",
        payload={"question": question, "history": history or []},
        timeout=timeout,
    )
    if result.status != 200:
        raise SmokeFailure("authenticated chat request failed")
    value = result.json()
    if not isinstance(value.get("answer_markdown"), str) or not value["answer_markdown"].strip():
        raise SmokeFailure("chat answer is empty")
    if _REFUSAL_LANGUAGE.search(value["answer_markdown"]):
        raise SmokeFailure("chat answer contains refusal language")
    _assert_ordered_citation_card_equality(value)
    _assert_returned_posters(opener, base_url, value, timeout)
    return value


def _assert_ordered_citation_card_equality(answer: Mapping[str, Any]) -> None:
    citations = answer.get("citations")
    movies = answer.get("movies")
    if not isinstance(citations, list) or not isinstance(movies, list) or not citations or not movies:
        raise SmokeFailure("ordered citation/card evidence is missing")
    citation_movie_ids: list[str] = []
    card_movie_ids: list[str] = []
    for citation in citations:
        if not isinstance(citation, dict) or not isinstance(citation.get("movie_id"), str):
            raise SmokeFailure("ordered citation/card evidence is invalid")
        citation_movie_ids.append(citation["movie_id"])
    for movie in movies:
        if not isinstance(movie, dict) or not isinstance(movie.get("movie_id"), str):
            raise SmokeFailure("ordered citation/card evidence is invalid")
        card_movie_ids.append(movie["movie_id"])
    if list(dict.fromkeys(citation_movie_ids)) != card_movie_ids:
        raise SmokeFailure("ordered citation/card equality failed")


def _assert_returned_posters(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    answer: Mapping[str, Any],
    timeout: float,
) -> None:
    movies = answer.get("movies")
    if not isinstance(movies, list):  # guarded by ordered equality; retained fail-closed
        raise SmokeFailure("returned movie cards are invalid")
    for movie in movies:
        if not isinstance(movie, dict):
            raise SmokeFailure("returned movie card is invalid")
        movie_id = movie.get("movie_id")
        poster_url = movie.get("poster_url")
        if not isinstance(movie_id, str) or not movie_id:
            raise SmokeFailure("returned movie card is invalid")
        if poster_url is None:
            continue
        expected_url = f"/api/posters/{urllib.parse.quote(movie_id, safe='')}"
        if poster_url != expected_url:
            raise SmokeFailure("returned poster URL is invalid")
        result = _request(opener, base_url, "GET", expected_url, timeout=timeout)
        _assert_webp_response(result)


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
            not isinstance(movie_id, str)
            or not movie_id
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
        citation.get("movie_id") if isinstance(citation, dict) else None
        for citation in citations
    ]
    if citation_movie_ids != [card["movie_id"] for card in cards]:
        raise SmokeFailure("recommendation citation/card equality failed")
    return cards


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
        or not 12 <= len(result.body) <= 16 * 1024 * 1024
        or result.body[:4] != b"RIFF"
        or result.body[8:12] != b"WEBP"
        or cache_directives != {"private", "no-store"}
        or re.fullmatch(r"[\x20-\x7e]{1,128}", rights_status) is None
    ):
        raise SmokeFailure("returned poster proxy contract failed")


def _assert_missing_poster(
    opener: urllib.request.OpenerDirector, base_url: str, movie_id: str, timeout: float
) -> None:
    result = _request(
        opener,
        base_url,
        "GET",
        f"/api/posters/{urllib.parse.quote(movie_id, safe='')}",
        timeout=timeout,
    )
    if result.status != 404:
        raise SmokeFailure("known unavailable poster was not absent")


def _assert_poster(
    opener: urllib.request.OpenerDirector, base_url: str, movie_id: str, timeout: float
) -> None:
    result = _request(
        opener,
        base_url,
        "GET",
        f"/api/posters/{urllib.parse.quote(movie_id, safe='')}",
        timeout=timeout,
    )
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


def _empty_checks() -> dict[str, bool]:
    return {
        "authenticated_config": False,
        "comedy_exact_three": False,
        "deep_aces_go_places": False,
        "deep_drunken_master": False,
        "followup_inherits_comedy_and_excludes_prior": False,
        "login": False,
        "logout": False,
        "metadata_answer": False,
        "known_unavailable_poster": False,
        "known_unavailable_poster_card": False,
        "poster_aces_go_places": False,
        "poster_drunken_master": False,
        "returned_posters": False,
        "post_logout_chat_rejected": False,
        "post_logout_config_rejected": False,
        "public_health": False,
        "s_tier_only_excludes_b_tier": False,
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
