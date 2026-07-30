from __future__ import annotations

import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "docs/playbooks/hk-film-rag-incremental-writing-playbook.md"
PAGE_BREAK = "<!-- PAGE_BREAK -->"
PAGE_TITLES = (
    "# 1｜目标：交付模型没有的电影知识",
    "# 2｜影片证据：五类直接交付物",
    "# 3｜研究增量：资料、分析与未知",
    "# 4｜交付包：学生最终提交什么",
)
REQUIRED_DELIVERABLES = (
    "带时间码的逐场景观察",
    "粤语对白、俚语和双关语",
    "不同发行与保存版本的差异",
    "容易遗漏的演职员与别名",
    "可复核的影片统计",
    "同期报刊、广告、票房与观众反应",
    "经许可的主创或从业者口述史",
    "不同资料之间的矛盾",
    "基于具体镜头的原创形式分析",
    "“目前无法确认”的问题",
)
BANNED_PROCESS_COPY = (
    "三遍看片法",
    "第一次：不停片通看",
    "第二次：只重看",
    "第三次：主动找反例",
    "五条观察通道",
    "学生应补出的逐镜链",
    "论证段落骨架",
)


class PlaybookContentContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SOURCE.read_text(encoding="utf-8")
        self.pages = [page.strip() for page in self.text.split(PAGE_BREAK)]

    def test_source_has_exactly_four_named_pages(self) -> None:
        self.assertEqual(len(self.pages), 4)
        self.assertEqual(tuple(page.splitlines()[0] for page in self.pages), PAGE_TITLES)

    def test_copy_includes_all_ten_high_increment_deliverables(self) -> None:
        for deliverable in REQUIRED_DELIVERABLES:
            self.assertIn(deliverable, self.text)

    def test_copy_specifies_final_package_instead_of_execution_process(self) -> None:
        for required in (
            "最终交付包",
            "知识卡集合",
            "证据索引",
            "原始附件",
            "权利与授权说明",
            "矛盾与未决清单",
            "每张知识卡的必要字段",
        ):
            self.assertIn(required, self.text)
        for banned in BANNED_PROCESS_COPY:
            self.assertNotIn(banned, self.text)

    def test_unresolved_questions_are_first_class_and_block_hallucination(self) -> None:
        for required in (
            "未决问题是正式研究成果",
            "目前无法确认",
            "已经查过的片源与资料范围",
            "不得为了给出完整答案",
            "不会被系统伪装成答案",
        ):
            self.assertIn(required, self.text)

    def test_copy_preserves_professional_evidence_boundaries(self) -> None:
        for required in (
            "片源版本",
            "实际时间码",
            "授权范围和引用限制",
            "没有外部证据时，不推测删改原因",
            "学生解释",
            "证据不能证明什么",
        ):
            self.assertIn(required, self.text)

    def test_copy_has_no_unfinished_or_fake_locator(self) -> None:
        self.assertIsNone(
            re.search(r"\b(?:TO(?:DO)|T(?:BD))\b", self.text, re.IGNORECASE)
        )
        self.assertNotRegex(self.text, r"00:[xX]{2}")
        self.assertNotRegex(self.text, r"[\u2010-\u2015]")


if __name__ == "__main__":
    unittest.main()
