#!/usr/bin/env python3
"""Convert docs/LLM-Model-Working-and-Responses.md to a professional PDF (stdlib only)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "docs" / "LLM-Model-Working-and-Responses.md"
OUT = ROOT / "docs" / "LLM-Model-Working-and-Responses.pdf"

PAGE_W, PAGE_H = 612, 792  # US Letter
MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 54, 54, 54, 54
CONTENT_W = PAGE_W - MARGIN_L - MARGIN_R


def escape_pdf(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
        .replace("\r", "")
    )


def wrap_text(text: str, max_chars: int) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return [""]
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    for w in words:
        trial = f"{cur} {w}".strip() if cur else w
        if len(trial) <= max_chars:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            # hard-break very long tokens
            while len(w) > max_chars:
                lines.append(w[:max_chars])
                w = w[max_chars:]
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


def parse_md(md: str) -> list[tuple[str, str]]:
    """Return list of (kind, text) blocks."""
    blocks: list[tuple[str, str]] = []
    lines = md.replace("\r\n", "\n").split("\n")
    i = 0
    in_code = False
    code_buf: list[str] = []
    table_buf: list[str] = []

    def flush_table() -> None:
        nonlocal table_buf
        if not table_buf:
            return
        rows = []
        for row in table_buf:
            if re.match(r"^\|[\s\-:|]+\|$", row.strip()):
                continue
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            rows.append(cells)
        table_buf = []
        if rows:
            blocks.append(("table", "\n".join(" | ".join(r) for r in rows)))

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            if in_code:
                blocks.append(("code", "\n".join(code_buf)))
                code_buf = []
                in_code = False
            else:
                flush_table()
                in_code = True
            i += 1
            continue
        if in_code:
            code_buf.append(line)
            i += 1
            continue
        if line.strip().startswith("|"):
            table_buf.append(line)
            i += 1
            continue
        flush_table()
        if not line.strip():
            blocks.append(("blank", ""))
        elif line.startswith("# "):
            blocks.append(("h1", line[2:].strip()))
        elif line.startswith("## "):
            blocks.append(("h2", line[3:].strip()))
        elif line.startswith("### "):
            blocks.append(("h3", line[4:].strip()))
        elif line.startswith("---"):
            blocks.append(("hr", ""))
        elif line.startswith("- ") or line.startswith("* "):
            blocks.append(("li", line[2:].strip()))
        elif re.match(r"^\d+\.\s", line.strip()):
            blocks.append(("li", re.sub(r"^\d+\.\s+", "", line.strip())))
        else:
            # strip markdown bold/italic lightly
            text = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
            text = re.sub(r"`([^`]+)`", r"\1", text)
            blocks.append(("p", text.strip()))
        i += 1
    flush_table()
    if in_code and code_buf:
        blocks.append(("code", "\n".join(code_buf)))
    return blocks


def build_pages_with_y(
    blocks: list[tuple[str, str]],
) -> list[list[tuple[str, float, str, int, float]]]:
    pages: list[list[tuple[str, float, str, int, float]]] = []
    page: list[tuple[str, float, str, int, float]] = []
    y = PAGE_H - MARGIN_T

    def new_page() -> None:
        nonlocal page, y
        pages.append(page)
        page = []
        y = PAGE_H - MARGIN_T

    def need(h: float) -> None:
        nonlocal y
        if y - h < MARGIN_B:
            new_page()

    def add_line(font: str, size: float, text: str, leading: float, indent: int = 0) -> None:
        nonlocal y
        need(leading)
        page.append((font, size, text, indent, y))
        y -= leading

    for kind, text in blocks:
        if kind == "blank":
            y -= 8
            continue
        if kind == "hr":
            need(14)
            page.append(("Helvetica", 9, "_" * 78, 0, y))
            y -= 14
            continue
        if kind == "h1":
            need(36)
            y -= 10
            for ln in wrap_text(text, 42):
                add_line("Helvetica-Bold", 18, ln, 22)
            y -= 6
        elif kind == "h2":
            need(30)
            y -= 12
            for ln in wrap_text(text, 48):
                add_line("Helvetica-Bold", 13, ln, 17)
            y -= 4
        elif kind == "h3":
            need(24)
            y -= 8
            for ln in wrap_text(text, 52):
                add_line("Helvetica-Bold", 11, ln, 14)
            y -= 2
        elif kind == "li":
            clean = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
            clean = re.sub(r"`([^`]+)`", r"\1", clean)
            for ln in wrap_text(f"• {clean}", 88):
                add_line("Helvetica", 9.5, ln, 12, 8)
        elif kind == "code":
            y -= 4
            for raw in text.split("\n"):
                for ln in wrap_text(raw if raw else " ", 92):
                    add_line("Courier", 7.5, ln, 10, 6)
            y -= 4
        elif kind == "table":
            y -= 4
            for raw in text.split("\n"):
                for ln in wrap_text(raw, 95):
                    add_line("Helvetica", 8, ln, 11, 0)
            y -= 4
        else:
            clean = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
            clean = re.sub(r"`([^`]+)`", r"\1", clean)
            for ln in wrap_text(clean, 92):
                add_line("Helvetica", 9.5, ln, 13)
    if page:
        pages.append(page)
    return pages or [[]]


def stream_for_page(
    ops: list[tuple[str, float, str, int, float]], page_num: int, page_count: int
) -> bytes:
    chunks = ["BT"]
    for font, size, text, indent, y in ops:
        x = MARGIN_L + indent
        safe = escape_pdf(text)
        chunks.append(f"/{font} {size:.1f} Tf")
        chunks.append(f"1 0 0 1 {x:.1f} {y:.1f} Tm")
        chunks.append(f"({safe}) Tj")
    # footer
    footer = f"LLM Model Working and Responses  |  Page {page_num} of {page_count}"
    chunks.append("/Helvetica 8 Tf")
    chunks.append(f"1 0 0 1 {MARGIN_L:.1f} 28 Tm")
    chunks.append(f"({escape_pdf(footer)}) Tj")
    chunks.append("ET")
    return "\n".join(chunks).encode("latin-1", errors="replace")


def write_pdf(pages: list[list[tuple[str, float, str, int, float]]], path: Path) -> None:
    objects: list[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)

    # 1: Catalog
    # 2: Pages
    # fonts 3,4,5
    font_helv = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_bold = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    font_cour = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")

    page_objs: list[int] = []
    content_objs: list[int] = []
    n = len(pages)
    for i, ops in enumerate(pages, start=1):
        stream = stream_for_page(ops, i, n)
        # Use uncompressed streams for simplicity
        content_id = add(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )
        content_objs.append(content_id)
        # page object placeholder filled later — need parent pages id
        page_objs.append(0)

    pages_id = len(objects) + 1 + len(pages)  # after we add page dicts
    # Actually: add page dicts now, then pages, then catalog
    real_page_ids: list[int] = []
    # We don't know pages_id yet. Two-pass: reserve.
    # Simpler: build all content first (done), then create page objects with parent = pages_id
    # Compute: current len = 3 fonts + n contents = 3 + n
    # Next objects: n page dicts, then 1 pages, then 1 catalog
    base = len(objects)
    pages_obj_num = base + len(pages) + 1
    for i, cid in enumerate(content_objs):
        page_dict = (
            f"<< /Type /Page /Parent {pages_obj_num} 0 R "
            f"/MediaBox [0 0 {PAGE_W} {PAGE_H}] "
            f"/Contents {cid} 0 R "
            f"/Resources << /Font << "
            f"/Helvetica {font_helv} 0 R "
            f"/Helvetica-Bold {font_bold} 0 R "
            f"/Courier {font_cour} 0 R "
            f">> >> >> >>"
        ).encode()
        real_page_ids.append(add(page_dict))

    kids = " ".join(f"{pid} 0 R" for pid in real_page_ids)
    pages_actual = add(
        f"<< /Type /Pages /Kids [{kids}] /Count {len(real_page_ids)} >>".encode()
    )
    assert pages_actual == pages_obj_num
    catalog = add(f"<< /Type /Catalog /Pages {pages_actual} 0 R >>".encode())

    # Write file
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode())
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode()
    )
    path.write_bytes(bytes(out))


def main() -> None:
    md = SRC.read_text(encoding="utf-8")
    blocks = parse_md(md)
    pages = build_pages_with_y(blocks)
    write_pdf(pages, OUT)
    print(f"Wrote {OUT} ({OUT.stat().st_size} bytes, {len(pages)} pages)")


if __name__ == "__main__":
    main()
