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
        (
            "哪些電影適合喜歡武打喜劇的觀眾？",
            {
                "genres_all": ("喜劇",),
                "genres_any": ("動作", "功夫", "武俠"),
                "title_terms_any": (),
                "credit_group_id": None,
                "credit_role": None,
                "credit_exact_names": (),
                "scope_label": "metadata",
            },
        ),
        (
            "有什麼關於兄弟情的香港電影？",
            {
                "genres_all": (),
                "genres_any": ("劇情", "動作", "犯罪"),
                "title_terms_any": ("兄弟", "手足"),
                "credit_group_id": None,
                "credit_role": None,
                "credit_exact_names": (),
                "scope_label": "title_keyword_proxy",
            },
        ),
        (
            "有沒有女性導演的香港電影？",
            {
                "genres_all": (),
                "genres_any": (),
                "title_terms_any": (),
                "credit_group_id": "female_directors_v1",
                "credit_role": "director",
                "credit_exact_names": (
                    "許鞍華",
                    "張婉婷",
                    "张婉婷",
                    "羅卓瑤",
                    "麥曦茵",
                    "麦曦茵",
                    "黃真真",
                    "岸西",
                ),
                "scope_label": "controlled_credit_group",
            },
        ),
        (
            "香港電影裡的殭屍題材",
            {
                "genres_all": (),
                "genres_any": ("恐怖", "喜劇"),
                "title_terms_any": ("殭屍", "僵屍"),
                "credit_group_id": None,
                "credit_role": None,
                "credit_exact_names": (),
                "scope_label": "title_keyword_proxy",
            },
        ),
        (
            "港片中的賭片有哪些？",
            {
                "genres_all": (),
                "genres_any": (),
                "title_terms_any": ("賭", "千王", "雀聖", "麻雀", "撲克"),
                "credit_group_id": None,
                "credit_role": None,
                "credit_exact_names": (),
                "scope_label": "title_keyword_proxy",
            },
        ),
        (
            "想找一部由女演員擔綱主角的劇情片。",
            {
                "genres_all": ("劇情",),
                "genres_any": (),
                "title_terms_any": (),
                "credit_group_id": "female_actors_v1",
                "credit_role": "actor",
                "credit_exact_names": (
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
                "scope_label": "controlled_credit_group",
            },
        ),
        (
            "哪幾部港片適合全家觀看？",
            {
                "genres_all": ("家庭",),
                "genres_any": (),
                "title_terms_any": (),
                "credit_group_id": None,
                "credit_role": None,
                "credit_exact_names": (),
                "scope_label": "family_genre_proxy",
            },
        ),
    ],
)
def test_bounded_discovery_queries_emit_exact_typed_constraints(
    question: str, expected: dict[str, object]
) -> None:
    """Breaks if a governed discovery query can reach unconstrained vector search."""
    plan = plan_recommendation(question, ())

    assert plan is not None
    assert {
        key: getattr(plan, key)
        for key in (
            "genres_all",
            "genres_any",
            "title_terms_any",
            "credit_group_id",
            "credit_role",
            "credit_exact_names",
            "scope_label",
        )
    } == expected


@pytest.mark.parametrize(
    ("traditional", "simplified"),
    [
        (
            "哪些電影適合喜歡武打喜劇的觀眾？",
            "哪些电影适合喜欢武打喜剧的观众？",
        ),
        (
            "有什麼關於兄弟情的香港電影？",
            "有什么关于兄弟情的香港电影？",
        ),
        ("有沒有女性導演的香港電影？", "有没有女性导演的香港电影？"),
        ("香港電影裡的殭屍題材", "香港电影里的僵尸题材"),
        ("港片中的賭片有哪些？", "港片中的赌片有哪些？"),
        (
            "想找一部由女演員擔綱主角的劇情片。",
            "想找一部由女演员担纲主角的剧情片。",
        ),
        ("哪幾部港片適合全家觀看？", "哪几部港片适合全家观看？"),
    ],
)
def test_simplified_discovery_queries_share_canonical_typed_constraints(
    traditional: str, simplified: str
) -> None:
    """Breaks if script variants produce different SQL-bound policy values."""
    traditional_plan = plan_recommendation(traditional, ())
    simplified_plan = plan_recommendation(simplified, ())

    assert traditional_plan is not None
    assert simplified_plan is not None
    fields = (
        "genres_all",
        "genres_any",
        "title_terms_any",
        "credit_group_id",
        "credit_role",
        "credit_exact_names",
        "scope_label",
    )
    assert tuple(getattr(simplified_plan, field) for field in fields) == tuple(
        getattr(traditional_plan, field) for field in fields
    )


@pytest.mark.parametrize(
    "question",
    (
        "想看喜劇電影",
        "想找一部喜劇電影",
        "哪些電影適合喜歡喜劇的觀眾？",
        "哪幾部港片是喜劇？",
        "有什麼電影是喜劇？",
    ),
)
def test_bounded_discovery_wording_is_structured_intent(question: str) -> None:
    """Breaks if common discovery wording silently falls into generic retrieval."""
    assert plan_recommendation(question, ()) is not None


@pytest.mark.parametrize(
    "question",
    (
        "想看節奏明快的香港動作片",
        "想看节奏明快的香港动作片",
        "想找一部快節奏的犯罪電影",
    ),
)
def test_discovery_wording_does_not_drop_unsupported_pace_criteria(
    question: str,
) -> None:
    """Breaks if a missing pace facet is silently weakened to a genre-only query."""
    assert plan_recommendation(question, ()) is None


def test_continuation_inherits_or_explicitly_replaces_typed_constraints() -> None:
    """Breaks if a follow-up loses its proxy policy or keeps it after a new filter."""
    history = (
        ConversationExchange(
            "有什麼關於兄弟情的香港電影？",
            "第一輪。",
            ("brother-1", "brother-2"),
        ),
    )

    inherited = plan_recommendation("還有別的嗎？", history)
    replaced = plan_recommendation("換成喜劇電影", history)

    assert inherited is not None
    assert inherited.title_terms_any == ("兄弟", "手足")
    assert inherited.genres_any == ("劇情", "動作", "犯罪")
    assert inherited.scope_label == "title_keyword_proxy"
    assert inherited.excluded_movie_ids == ("brother-1", "brother-2")
    assert replaced is not None
    assert replaced.genres == ("喜劇",)
    assert replaced.genres_all == ()
    assert replaced.genres_any == ()
    assert replaced.title_terms_any == ()
    assert replaced.scope_label == "metadata"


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
