"""Focused behavioral regressions for conversational recommendation planning."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from hk_movie_rag import retrieval
from hk_movie_rag.retrieval import ConversationExchange, plan_recommendation


def test_english_movie_count_and_bare_from_year_are_bounded_constraints() -> None:
    """Breaks if English count/year wording silently falls back to planner defaults."""
    plan = plan_recommendation("recommend 3 action movies from 2010", ())

    assert plan is not None
    assert plan.requested_count == 3
    assert plan.genres == ("動作",)
    assert (plan.year_from, plan.year_to) == (2010, None)


@pytest.mark.parametrize(
    ("question", "genres", "year_range"),
    [
        ("八十年代警匪片有哪些代表？", ("犯罪",), (1980, 1989)),
        ("六七十年代的香港武俠片有什麼代表作品？", ("武俠",), (1960, 1979)),
    ],
)
def test_chinese_decade_representative_lists_use_structured_retrieval(
    question: str,
    genres: tuple[str, ...],
    year_range: tuple[int, int],
) -> None:
    """Breaks if representative works fall back to unsupported generic generation."""
    plan = plan_recommendation(question, ())

    assert plan is not None
    assert plan.genres == genres
    assert (plan.year_from, plan.year_to) == year_range


def test_representative_characteristics_are_not_misread_as_a_movie_list() -> None:
    """Breaks if a request for genre characteristics becomes a title recommendation."""
    assert plan_recommendation("香港動作喜劇有什麼代表特色？", ()) is None


@pytest.mark.parametrize(
    ("genre", "canonical"),
    [
        ("愛情", "愛情"),
        ("傳記", "傳記"),
        ("動畫", "動畫"),
        ("動作", "動作"),
        ("犯罪", "犯罪"),
        ("歌舞", "歌舞"),
        ("功夫", "功夫"),
        ("怪獸", "怪獸"),
        ("黑色電影", "黑色電影"),
        ("夥伴", "夥伴"),
        ("紀錄片", "紀錄片"),
        ("家庭", "家庭"),
        ("間諜", "間諜"),
        ("監獄", "監獄"),
        ("驚慄", "驚慄"),
        ("驚悚", "驚悚"),
        ("劇情", "劇情"),
        ("科幻", "科幻"),
        ("恐怖", "恐怖"),
        ("歷史", "歷史"),
        ("冒險", "冒險"),
        ("奇幻", "奇幻"),
        ("青春", "青春"),
        ("情色", "情色"),
        ("武俠", "武俠"),
        ("西部", "西部"),
        ("喜劇", "喜劇"),
        ("新聞", "新聞"),
        ("懸疑", "懸疑"),
        ("音樂", "音樂"),
        ("運動", "運動"),
        ("災難", "災難"),
        ("戰爭", "戰爭"),
    ],
)
def test_every_v12_release_genre_is_an_observable_structured_filter(
    genre: str, canonical: str
) -> None:
    """Breaks if any canonical token in the governed v1.2 Release is omitted."""
    plan = plan_recommendation(f"推薦一部{genre}電影", ())

    assert plan is not None
    assert plan.genres == (canonical,)


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        ("功夫", "功夫"),
        ("怪兽", "怪獸"),
        ("黑色电影", "黑色電影"),
        ("伙伴", "夥伴"),
        ("间谍", "間諜"),
        ("监狱", "監獄"),
        ("惊栗", "驚慄"),
        ("青春", "青春"),
        ("情色", "情色"),
        ("西部", "西部"),
        ("新闻", "新聞"),
        ("灾难", "災難"),
        ("kung fu", "功夫"),
        ("monster", "怪獸"),
        ("film noir", "黑色電影"),
        ("buddy", "夥伴"),
        ("spy", "間諜"),
        ("prison", "監獄"),
        ("youth", "青春"),
        ("erotic", "情色"),
        ("western", "西部"),
        ("news", "新聞"),
        ("disaster", "災難"),
    ],
)
def test_new_release_genres_accept_unambiguous_simplified_or_english_aliases(
    alias: str, canonical: str
) -> None:
    """Breaks if common user wording cannot reach its governed Release token."""
    plan = plan_recommendation(f"recommend {alias} movies", ())

    assert plan is not None
    assert plan.genres == (canonical,)


def test_count_only_history_turn_updates_the_effective_continuation_count() -> None:
    """Breaks if a chained count override is skipped while history is reconstructed."""
    history = (
        ConversationExchange("推薦3部喜劇", "第一輪。", ("a", "b", "c")),
        ConversationExchange("再来2部", "第二輪。", ("d", "e")),
    )

    plan = plan_recommendation("还有别的吗", history)

    assert plan is not None
    assert plan.requested_count == 2
    assert plan.genres == ("喜劇",)
    assert plan.excluded_movie_ids == ("a", "b", "c", "d", "e")


@pytest.mark.parametrize(
    "question",
    (
        "推荐3部2010电影",
        "recommend 3 movies 2010",
    ),
)
def test_standalone_four_digit_year_is_an_exact_filter(question: str) -> None:
    plan = plan_recommendation(question, ())

    assert plan is not None
    assert plan.requested_count == 3
    assert plan.year_from == 2010
    assert plan.year_to == 2010


@pytest.mark.parametrize(
    "question",
    (
        "推荐周星驰的好电影",
        "推薦周星馳的好電影",
    ),
)
def test_person_wording_routes_to_a_plan_with_backward_compatible_defaults(
    question: str,
) -> None:
    """Breaks if a person-qualified request bypasses deterministic recommendation planning."""
    plan = plan_recommendation(question, ())

    assert plan is not None
    assert plan.person_name is None
    assert plan.person_role is None
    assert plan.person_exact_names == ()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("香港動作喜劇有什麼代表特色？", True),
        ("經典武俠片有哪些？", True),
        ("推薦一本小說", False),
        ("今天天氣怎麼樣？", False),
    ],
)
def test_public_governed_movie_filter_signal_has_no_recommendation_side_effects(
    question: str, expected: bool
) -> None:
    """Breaks if the domain gate must import retrieval's private planning internals."""
    assert retrieval.has_governed_movie_filter(question) is expected


def test_resolved_person_is_an_immutable_typed_value() -> None:
    """Breaks if repository resolution can return an untyped or mutable person result."""
    resolved_type = getattr(retrieval, "ResolvedPerson", None)

    assert resolved_type is not None
    person = resolved_type("周星馳", "actor")
    assert (person.name, person.role) == ("周星馳", "actor")
    assert person.exact_names == ()
    equivalent = resolved_type(
        "廖啓智", "actor", ("廖啓智", "廖啟智")
    )
    assert equivalent.exact_names == ("廖啓智", "廖啟智")
    with pytest.raises(FrozenInstanceError):
        person.name = "成龍"
