from __future__ import annotations

import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "docs/playbooks/hk-film-rag-incremental-writing-playbook.md"
PAGE_BREAK = "<!-- PAGE_BREAK -->"
PAGE_TITLES = (
    "# 1｜什么样的电影分析对 RAG 有用",
    "# 2｜怎样快速写出可用知识块",
    "# 3｜《最佳拍档》：可用与不可用",
    "# 4｜直接套用：模板与交付检查",
)
BANNED = (
    "A 组",
    "B 组",
    "N/U/E/A",
    "CONTEXT",
    "ACCEPT",
    "UNRESOLVED",
    "REJECT",
    "评分",
    "分数",
    "百分比",
    "通过率",
    "加权总分",
    "00:xx",
)


class PlaybookContentContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SOURCE.read_text(encoding="utf-8")
        self.pages = [page.strip() for page in self.text.split(PAGE_BREAK)]

    def test_source_has_exactly_four_named_pages(self) -> None:
        self.assertEqual(len(self.pages), 4)
        self.assertEqual(tuple(page.splitlines()[0] for page in self.pages), PAGE_TITLES)

    def test_copy_uses_only_binary_gate(self) -> None:
        self.assertIn("可用", self.text)
        self.assertIn("不可用", self.text)
        for banned in BANNED:
            self.assertNotIn(banned, self.text)

    def test_copy_contains_actionable_evidence_rules(self) -> None:
        for required in (
            "片源版本",
            "实际时间码",
            "来源能够打开并支持原声明",
            "事实、观察、解释",
            "没有已知事实错误",
            "一个知识块只解决一个问题",
        ):
            self.assertIn(required, self.text)

    def test_series_correction_has_human_readable_source(self) -> None:
        self.assertIn("1982-1989", self.text)
        self.assertIn("四部续集", self.text)
        self.assertIn(
            "https://www.fortunestarentertainment.com/acesgoplacesv.html",
            self.text,
        )

    def test_unverified_chase_example_is_not_presented_as_observation(self) -> None:
        self.assertIn("追逐段落在未核验前不可用", self.text)
        self.assertIn("若核对片源版本、场景和实际时间码后确认", self.text)
        self.assertNotIn(
            "在一段追逐中，低角度镜头让车辆和道路边缘占据画面前景",
            self.text,
        )

    def test_copy_has_no_unfinished_or_fake_locator(self) -> None:
        self.assertIsNone(
            re.search(r"\b(?:TO(?:DO)|T(?:BD))\b", self.text, re.IGNORECASE)
        )
        self.assertNotRegex(self.text, r"00:[xX]{2}")
        self.assertNotRegex(self.text, r"[\u2010-\u2015]")


if __name__ == "__main__":
    unittest.main()
