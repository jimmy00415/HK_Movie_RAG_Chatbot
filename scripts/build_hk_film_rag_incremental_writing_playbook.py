from __future__ import annotations

import argparse
import html
import re
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, StyleSheet1
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, Frame, HRFlowable, Paragraph, Spacer


PAGE_BREAK = "<!-- PAGE_BREAK -->"
FONT_REGULAR = Path(r"C:\Windows\Fonts\Deng.ttf")
FONT_BOLD = Path(r"C:\Windows\Fonts\Dengb.ttf")
FONT_NAME = "PlaybookDeng"
FONT_BOLD_NAME = "PlaybookDengBold"

NAVY = colors.HexColor("#102A43")
GREEN = colors.HexColor("#287A55")
RED = colors.HexColor("#B53A3A")


class LayoutOverflowError(RuntimeError):
    pass


def read_source_pages(source_path: Path) -> list[str]:
    text = source_path.read_text(encoding="utf-8")
    pages = [page.strip() for page in text.split(PAGE_BREAK)]
    if len(pages) != 4 or any(not page for page in pages):
        raise ValueError("source must contain exactly four non-empty pages")
    return pages


def format_inline(text: str) -> str:
    escaped = html.escape(text, quote=True)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^)]+)\)",
        r'<link href="\2" color="#1E5A82"><u>\1</u></link>',
        escaped,
    )
    return escaped


def register_fonts() -> None:
    for path in (FONT_REGULAR, FONT_BOLD):
        if not path.is_file():
            raise FileNotFoundError(f"required font not found: {path}")
    pdfmetrics.registerFont(TTFont(FONT_NAME, str(FONT_REGULAR)))
    pdfmetrics.registerFont(TTFont(FONT_BOLD_NAME, str(FONT_BOLD)))
    pdfmetrics.registerFontFamily(
        FONT_NAME,
        normal=FONT_NAME,
        bold=FONT_BOLD_NAME,
        italic=FONT_NAME,
        boldItalic=FONT_BOLD_NAME,
    )


def make_styles() -> StyleSheet1:
    styles = StyleSheet1()
    styles.add(
        ParagraphStyle(
            "page_title",
            fontName=FONT_BOLD_NAME,
            fontSize=16,
            leading=20,
            textColor=NAVY,
            alignment=TA_LEFT,
            spaceAfter=4 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "section",
            fontName=FONT_BOLD_NAME,
            fontSize=11.5,
            leading=15,
            textColor=NAVY,
            spaceBefore=2 * mm,
            spaceAfter=1.5 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "subsection",
            fontName=FONT_BOLD_NAME,
            fontSize=10,
            leading=13,
            textColor=NAVY,
            spaceBefore=1.5 * mm,
            spaceAfter=1 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "body",
            fontName=FONT_NAME,
            fontSize=9.2,
            leading=12.1,
            textColor=colors.HexColor("#243B53"),
            alignment=TA_LEFT,
            spaceAfter=2.5 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "bullet",
            parent=styles["body"],
            leftIndent=5 * mm,
            firstLineIndent=-3.5 * mm,
            bulletIndent=0,
            spaceAfter=1.2 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "ordered",
            parent=styles["body"],
            leftIndent=5 * mm,
            firstLineIndent=-5 * mm,
            spaceAfter=1.2 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "usable",
            parent=styles["body"],
            backColor=colors.HexColor("#E8F5EE"),
            borderColor=GREEN,
            borderWidth=0.8,
            borderPadding=2.5 * mm,
            textColor=colors.HexColor("#1D4D36"),
            spaceBefore=1 * mm,
            spaceAfter=3 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "unusable",
            parent=styles["body"],
            backColor=colors.HexColor("#FBEDEE"),
            borderColor=RED,
            borderWidth=0.8,
            borderPadding=2.5 * mm,
            textColor=colors.HexColor("#6B2424"),
            spaceBefore=1 * mm,
            spaceAfter=3 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "template",
            parent=styles["body"],
            backColor=colors.HexColor("#EDF2F7"),
            borderColor=colors.HexColor("#9FB3C8"),
            borderWidth=0.6,
            borderPadding=2 * mm,
            spaceAfter=2 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            "source_note",
            parent=styles["body"],
            fontSize=9,
            leading=11.7,
            textColor=colors.HexColor("#486581"),
            leftIndent=3 * mm,
            borderColor=colors.HexColor("#BCCCDC"),
            borderWidth=0.5,
            borderPadding=1.5 * mm,
        )
    )
    return styles


def _append_paragraph(flowables: list[Flowable], lines: list[str], styles: StyleSheet1) -> None:
    if not lines:
        return
    text = " ".join(line.strip() for line in lines)
    style = styles["source_note"] if text.startswith("来源：") else styles["body"]
    flowables.append(Paragraph(format_inline(text), style))
    lines.clear()


def markdown_to_flowables(markdown: str, styles: StyleSheet1) -> list[Flowable]:
    flowables: list[Flowable] = []
    paragraph_lines: list[str] = []
    in_code_fence = False

    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            _append_paragraph(flowables, paragraph_lines, styles)
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            raise ValueError("code fences are not supported in playbook pages")
        if line.startswith("<!--") or line.endswith("-->"):
            raise ValueError(f"unsupported page directive: {line}")
        if not line:
            _append_paragraph(flowables, paragraph_lines, styles)
            continue
        if line == "---":
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.extend((Spacer(1, 1 * mm), HRFlowable(width="100%", color=colors.HexColor("#BCCCDC")), Spacer(1, 2 * mm)))
            continue
        if line.startswith("### "):
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.append(Paragraph(format_inline(line[4:]), styles["subsection"]))
            continue
        if line.startswith("## "):
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.append(Paragraph(format_inline(line[3:]), styles["section"]))
            continue
        if line.startswith("# "):
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.append(Paragraph(format_inline(line[2:]), styles["page_title"]))
            continue
        if line.startswith("> "):
            _append_paragraph(flowables, paragraph_lines, styles)
            callout = line[2:]
            if "警告" in callout:
                style = styles["unusable"]
            elif "核心标准" in callout:
                style = styles["usable"]
            else:
                raise ValueError("callouts must include 核心标准 or 警告")
            flowables.append(Paragraph(format_inline(callout), style))
            continue
        if line.startswith("- "):
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.append(Paragraph(format_inline(line[2:]), styles["bullet"], bulletText="•"))
            continue
        if re.match(r"^\d+\.\s+", line):
            _append_paragraph(flowables, paragraph_lines, styles)
            flowables.append(Paragraph(format_inline(line), styles["ordered"]))
            continue
        paragraph_lines.append(line)

    if in_code_fence:
        raise ValueError("unclosed code fence")
    _append_paragraph(flowables, paragraph_lines, styles)
    return flowables


def draw_header_footer(canvas: Canvas, page_number: int) -> None:
    canvas.saveState()
    canvas.setStrokeColor(colors.HexColor("#BCCCDC"))
    canvas.setLineWidth(0.4)
    canvas.line(16 * mm, A4[1] - 11 * mm, A4[0] - 16 * mm, A4[1] - 11 * mm)
    canvas.line(16 * mm, 10 * mm, A4[0] - 16 * mm, 10 * mm)
    canvas.setFillColor(NAVY)
    canvas.setFont(FONT_NAME, 8.5)
    canvas.drawString(16 * mm, A4[1] - 8 * mm, "香港电影 RAG 知识增量写作手册 · v4.0")
    canvas.setFillColor(colors.HexColor("#486581"))
    canvas.setFont(FONT_NAME, 8)
    canvas.drawRightString(A4[0] - 16 * mm, 6.5 * mm, f"Jimmy Chen · 2026-07-30 · {page_number}/4")
    canvas.restoreState()


def render_page(canvas: Canvas, page_markdown: str, page_number: int) -> None:
    draw_header_footer(canvas, page_number)
    flowables = markdown_to_flowables(page_markdown, make_styles())
    frame = Frame(16 * mm, 14 * mm, A4[0] - 32 * mm, A4[1] - 29 * mm, showBoundary=0)
    frame.addFromList(flowables, canvas)
    if flowables:
        raise LayoutOverflowError(f"page {page_number} content overflowed")


def build_pdf(source_path: Path, output_path: Path) -> Path:
    register_fonts()
    pages = read_source_pages(source_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas = Canvas(str(output_path), pagesize=A4, pageCompression=1)
    canvas.setTitle("香港电影 RAG 知识增量写作手册")
    canvas.setAuthor("Jimmy Chen")
    canvas.setSubject("香港电影 RAG 知识增量写作手册")
    for page_number, page_markdown in enumerate(pages, 1):
        render_page(canvas, page_markdown, page_number)
        if page_number < len(pages):
            canvas.showPage()
    canvas.save()
    return output_path


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--source",
        type=Path,
        default=repo_root / "docs/playbooks/hk-film-rag-incremental-writing-playbook.md",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=repo_root / "tmp/pdfs/hk-film-rag-incremental-writing-playbook.pdf",
    )
    args = parser.parse_args()
    print(build_pdf(args.source, args.output).resolve())


if __name__ == "__main__":
    main()
