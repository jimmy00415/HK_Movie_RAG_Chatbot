from __future__ import annotations

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfReader


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts/build_hk_film_rag_incremental_writing_playbook.py"
SOURCE = REPO_ROOT / "docs/playbooks/hk-film-rag-incremental-writing-playbook.md"
ORIGINAL = REPO_ROOT / "Hong_Kong_Film_RAG_Writing_Playbook_Jimmy_Chen.pdf"
ORIGINAL_SHA256 = "8ce2e03268c976b49c87f0e6412a67ee6afd93156a0a097c3cfada9b9b17702f"
PAGE_TITLES = (
    "1｜目标：交付模型没有的电影知识",
    "2｜影片证据：五类直接交付物",
    "3｜研究增量：资料、分析与未知",
    "4｜交付包：学生最终提交什么",
)


def load_builder():
    spec = importlib.util.spec_from_file_location("playbook_builder", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PlaybookPdfContractTest(unittest.TestCase):
    def test_original_pdf_hash_is_unchanged(self) -> None:
        digest = hashlib.sha256(ORIGINAL.read_bytes()).hexdigest()
        self.assertEqual(digest, ORIGINAL_SHA256)

    def test_builder_produces_four_extractable_pages(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "playbook.pdf"
            builder.build_pdf(SOURCE, output)
            reader = PdfReader(output)
            self.assertEqual(len(reader.pages), 4)
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
            for title in PAGE_TITLES:
                self.assertIn(title, text)
            self.assertIn("逐场景观察", text)
            self.assertIn("粤语对白", text)
            self.assertIn("口述史", text)
            self.assertIn("目前无法确认", text)
            self.assertIn("最终交付包", text)
            self.assertNotIn("三遍看片法", text)

    def test_pdf_metadata_identifies_training_artifact(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "playbook.pdf"
            builder.build_pdf(SOURCE, output)
            metadata = PdfReader(output).metadata
            self.assertEqual(metadata.title, "香港电影 RAG 知识增量写作手册")
            self.assertEqual(metadata.author, "Jimmy Chen")
            self.assertEqual(metadata.subject, "香港电影 RAG 知识增量写作手册")

    def test_numbered_deliverables_render_as_separate_items(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "playbook.pdf"
            builder.build_pdf(SOURCE, output)
            page_text = PdfReader(output).pages[1].extract_text() or ""
            for item in (
                "\n1. 带时间码的逐场景观察",
                "\n2. 粤语对白、俚语和双关语",
                "\n3. 不同发行与保存版本的差异",
                "\n4. 容易遗漏的演职员与别名",
                "\n5. 可复核的影片统计",
            ):
                self.assertIn(item, page_text)


if __name__ == "__main__":
    unittest.main()
