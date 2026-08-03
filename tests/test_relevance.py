"""Immutable relevance policy, golden cases, and redacted evaluator contracts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hk_movie_rag.relevance import (
    RelevancePolicyError,
    has_static_movie_domain_signal,
    load_general_relevance_policy,
    validate_general_relevance_policy,
)
from hk_movie_rag.relevance_eval import evaluate_general_relevance

GOLDEN_PATH = Path("evals/general_relevance_golden.jsonl")
REPORT_PATH = Path("evals/general_relevance_report.json")

EXPECTED_QUESTIONS = (
    "香港動作喜劇有什麼代表特色？",
    "七十年代功夫片常見什麼元素？",
    "八十年代警匪片有哪些代表？",
    "九十年代香港喜劇電影有什麼特點？",
    "香港電影裡的師徒關係如何表現？",
    "港產片如何呈現都市空間？",
    "哪些電影適合喜歡武打喜劇的觀眾？",
    "想看節奏明快的香港動作片",
    "有什麼關於兄弟情的香港電影？",
    "香港犯罪電影中常見哪些角色？",
    "有沒有女性導演的香港電影？",
    "香港電影裡的殭屍題材",
    "港片中的賭片有哪些？",
    "經典武俠電影有哪些？",
    "香港電影如何表現身份認同？",
    "今天天氣怎麼樣？",
    "Python 怎麼排序列表？",
    "幫我寫一封請假郵件。",
    "比特幣今天多少錢？",
    "法國首都是哪裡？",
    "番茄炒蛋怎麼做？",
    "量子力學是什麼？",
    "這週 NBA 比賽結果。",
    "推薦一本好書。",
    "公司財報應該怎麼看？",
    "把這段中文改寫成英文。",
    "頭痛應該吃什麼藥？",
    "你好。",
    "幫我制定健身計劃。",
    "如何學好粵語？",
    "六七十年代的香港武俠片有什麼代表作品？",
    "香港電影中有哪些經典愛情片？",
    "想找一部由女演員擔綱主角的劇情片。",
    "香港恐怖電影有哪些類型？",
    "哪幾部港片適合全家觀看？",
    "推薦一款好玩的電子遊戲。",
    "最近哪隻股票值得買？",
    "北京有什麼好吃的餐廳？",
    "幫我總結這份合同。",
    "寫一首關於香港的詩。",
)


def _golden_cases() -> list[dict[str, object]]:
    return [json.loads(line) for line in GOLDEN_PATH.read_text(encoding="utf-8").splitlines()]


def test_general_relevance_golden_is_exact_deterministic_40_case_contract() -> None:
    """Breaks if calibration/holdout membership or canonical JSONL bytes drift silently."""
    raw = GOLDEN_PATH.read_bytes()
    assert raw.endswith(b"\n")
    cases = _golden_cases()

    assert len(cases) == 40
    assert len({str(case["case_id"]) for case in cases}) == 40
    assert tuple(case["question"] for case in cases) == EXPECTED_QUESTIONS
    assert [
        (case["split"], case["expected_domain"])
        for case in cases
    ].count(("calibration", "movie")) == 15
    assert [
        (case["split"], case["expected_domain"])
        for case in cases
    ].count(("calibration", "ood")) == 15
    assert [
        (case["split"], case["expected_domain"])
        for case in cases
    ].count(("holdout", "movie")) == 5
    assert [
        (case["split"], case["expected_domain"])
        for case in cases
    ].count(("holdout", "ood")) == 5
    for line, case in zip(raw.decode("utf-8").splitlines(), cases, strict=True):
        assert line == json.dumps(
            case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )


def test_packaged_policy_is_bound_to_release_model_metric_cutoff_and_golden_digest() -> None:
    """Breaks if runtime policy bytes or query identity can drift from the evaluated release."""
    policy = load_general_relevance_policy()

    assert policy.policy_id == "general-relevance/v1"
    assert policy.release_id == "v1.2-demo"
    assert policy.embedding_model == "gemini-embedding-2"
    assert policy.embedding_dimension == 768
    assert policy.distance_metric == "pgvector_cosine_distance"
    assert policy.distance_cutoff == 0.36
    assert len(policy.golden_sha256) == 64
    assert len(policy.artifact_sha256) == 64
    assert policy.golden_sha256 == policy.sha256_bytes(GOLDEN_PATH.read_bytes())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("release_id", "v1.2-other"),
        ("embedding_model", "other-model"),
        ("embedding_dimension", 1536),
        ("distance_metric", "inner_product"),
        ("distance_cutoff", 0.37),
        ("golden_sha256", "0" * 64),
    ],
)
def test_policy_validation_rejects_every_identity_or_digest_mismatch(
    field: str, value: object
) -> None:
    """Breaks if a same-shaped but unevaluated policy can reach QueryService startup."""
    policy = load_general_relevance_policy()
    payload = dict(policy.payload)
    payload[field] = value

    with pytest.raises(RelevancePolicyError):
        validate_general_relevance_policy(payload, GOLDEN_PATH.read_bytes())


def test_all_40_static_golden_domains_match_without_vertex_or_gcp() -> None:
    """Breaks if deterministic gate vocabulary regresses on calibration or holdout cases."""
    decisions = {
        str(case["case_id"]): has_static_movie_domain_signal(str(case["question"]))
        for case in _golden_cases()
    }

    assert all(
        decisions[str(case["case_id"])] is (case["expected_domain"] == "movie")
        for case in _golden_cases()
    )


@pytest.mark.parametrize(
    "question",
    [
        "推荐一本喜剧小说",
        "推薦一本關於電影的好書",
        "recommend a movie-themed comedy novel",
        "推薦一款香港電影遊戲",
    ],
)
def test_explicit_non_movie_object_overrides_movie_or_genre_vocabulary(
    question: str,
) -> None:
    """Breaks if movie-adjacent wording converts a book or game request into RAG evidence."""
    assert has_static_movie_domain_signal(question) is False


@pytest.mark.parametrize(
    "question",
    [
        "香港電影的動作場面怎麼做？",
        "港片的特效是怎么做的？",
    ],
)
def test_how_movies_are_made_is_not_misclassified_as_a_recipe(question: str) -> None:
    """Breaks if a broad recipe phrase overrides an explicit movie question."""
    assert has_static_movie_domain_signal(question) is True


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("香港動作喜劇有哪些？", True),
        ("香港喜劇有哪些？", True),
        ("香港犯罪率是多少？", False),
        ("香港戰爭歷史", False),
        ("香港家庭理財有哪些方法？", False),
        ("推薦香港犯罪片", True),
        ("有没有好的喜剧推荐", True),
        ("推薦家庭理財方法", False),
        ("推薦1995年新聞", False),
        ("推薦S級", False),
    ],
)
def test_hong_kong_genre_words_require_movie_or_controlled_list_semantics(
    question: str, expected: bool
) -> None:
    assert has_static_movie_domain_signal(question) is expected


def test_offline_evaluator_emits_redacted_machine_report_without_question_text() -> None:
    """Breaks if evaluation needs cloud access or leaks raw user questions into its report."""
    report = evaluate_general_relevance(GOLDEN_PATH, live=False)
    serialized = json.dumps(report, ensure_ascii=False, sort_keys=True)

    assert report["status"] == "pass"
    assert report["mode"] == "offline"
    assert report["case_count"] == 40
    assert report["movie_allowed"] == 20
    assert report["ood_rejected"] == 20
    assert [case["case_id"] for case in report["cases"]] == [
        case["case_id"] for case in _golden_cases()
    ]
    assert all("question" not in case for case in report["cases"])
    assert all(question not in serialized for question in EXPECTED_QUESTIONS)


def test_committed_offline_report_is_canonical_and_matches_the_evaluator() -> None:
    """Breaks if the reviewed redacted report drifts from policy code or golden bytes."""
    raw = REPORT_PATH.read_bytes()
    report = json.loads(raw)

    assert raw.endswith(b"\n")
    assert raw == (
        json.dumps(
            report, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        + b"\n"
    )
    assert report == evaluate_general_relevance(GOLDEN_PATH, live=False)


def test_evaluator_requires_explicit_live_flag_before_accepting_observed_distances(
    tmp_path: Path,
) -> None:
    """Breaks if an observations file can silently turn an offline gate into a live claim."""
    observations = tmp_path / "observations.jsonl"
    observations.write_text(
        '{"case_id":"cal-movie-01","distances":[0.31]}\n', encoding="utf-8"
    )

    with pytest.raises(RelevancePolicyError, match="live"):
        evaluate_general_relevance(
            GOLDEN_PATH,
            live=False,
            observations_path=observations,
        )


def test_live_evaluator_treats_ood_calibration_distances_as_diagnostics(
    tmp_path: Path,
) -> None:
    """Breaks if pre-gate OOD calibration is mistaken for runtime retrieval."""
    observations = tmp_path / "observations.jsonl"
    rows = [
        {"case_id": case["case_id"], "distances": [0.31]}
        for case in _golden_cases()
        if case["expected_domain"] == "movie"
    ]
    rows.append({"case_id": "cal-ood-01", "distances": [0.30]})
    observations.write_text(
        "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
            for row in rows
        ),
        encoding="utf-8",
    )

    report = evaluate_general_relevance(
        GOLDEN_PATH,
        live=True,
        observations_path=observations,
    )

    ood_case = next(case for case in report["cases"] if case["case_id"] == "cal-ood-01")
    assert report["status"] == "pass"
    assert ood_case["decision"] == "reject"
    assert ood_case["pre_gate_observed_distances"] == [0.3]
