from __future__ import annotations

import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "docs/playbooks/hk-film-rag-incremental-writing-playbook.md"
PAGE_BREAK = "<!-- PAGE_BREAK -->"
PAGE_TITLES = (
    "# 1｜目标：写出 AI 无法凭空生成的分析",
    "# 2｜看片：把感受变成一手证据",
    "# 3｜论证：《最佳拍档》示范",
    "# 4｜交付：一篇专业分析怎样完成",
)
BANNED = (
    "A 组",
    "B 组",
    "二元关口",
    "可用与不可用",
    "加权总分",
    "通过率",
    "百分比",
    "五分钟一小高潮",
    "低机位车载镜头",
    "中远景维持人物位置",
    "卡通化音效",
    "四部续集",
    "00:xx",
)


class PlaybookContentContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SOURCE.read_text(encoding="utf-8")
        self.pages = [page.strip() for page in self.text.split(PAGE_BREAK)]

    def test_source_has_exactly_four_named_pages(self) -> None:
        self.assertEqual(len(self.pages), 4)
        self.assertEqual(tuple(page.splitlines()[0] for page in self.pages), PAGE_TITLES)

    def test_copy_centers_original_viewing_and_formal_analysis(self) -> None:
        for required in (
            "一手观影证据",
            "片源版本",
            "实际时间码",
            "镜头编号",
            "场面调度",
            "摄影与剪辑",
            "声音",
            "表演",
            "叙事与观众位置",
            "反例",
            "关系型论点",
        ):
            self.assertIn(required, self.text)

    def test_best_partner_example_is_specific_without_invented_shots(self) -> None:
        self.assertIn("寻找钻石的线索被设置为女性臀部上的纹身", self.text)
        self.assertIn("本页示范的是怎样提出专业问题，不替你虚构镜头", self.text)
        self.assertIn("这不是可直接提交的结论", self.text)
        self.assertIn("镜头 A【实际时间码／景别／人物位置】", self.text)
        for unsupported in BANNED:
            self.assertNotIn(unsupported, self.text)

    def test_copy_sets_professional_fact_boundary(self) -> None:
        for required in (
            "事实性错误",
            "历史主张",
            "可靠来源",
            "影片事实、你的观察、你的解释和外部资料",
            "RAG 只负责检索已经完成的分析",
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
