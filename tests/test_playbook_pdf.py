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
    "1｜什么样的电影分析对 RAG 有用",
    "2｜怎样快速写出可用知识块",
    "3｜《最佳拍档》：可用与不可用",
    "4｜直接套用：模板与交付检查",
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
            self.assertIn("可用", text)
            self.assertIn("不可用", text)
            self.assertNotIn("N/U/E/A", text)
            self.assertNotIn("A 组", text)
            self.assertNotIn("B 组", text)

    def test_pdf_metadata_identifies_training_artifact(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "playbook.pdf"
            builder.build_pdf(SOURCE, output)
            metadata = PdfReader(output).metadata
            self.assertEqual(metadata.title, "香港电影 RAG 知识增量写作手册")
            self.assertEqual(metadata.author, "Jimmy Chen")
            self.assertEqual(metadata.subject, "香港电影 RAG 知识增量写作手册")

    def test_ordered_workflow_steps_render_as_separate_list_items(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "playbook.pdf"
            builder.build_pdf(SOURCE, output)
            page_text = PdfReader(output).pages[1].extract_text() or ""
            for item in (
                "\n1. 选定一个可回答的问题。",
                "\n2. 看片或查资料时记录证据：",
                "\n3. 写成自足的一段：",
                "\n4. 过一遍是或否的二元关口；",
            ):
                self.assertIn(item, page_text)


if __name__ == "__main__":
    unittest.main()
