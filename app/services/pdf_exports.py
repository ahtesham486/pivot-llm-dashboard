"""Private, deterministic saved-version PDFs with the exact JSON source attached."""

import hashlib
import json
import threading
import unicodedata
from io import BytesIO
from pathlib import Path

from app.core.config import get_settings
from app.core.errors import AppError

_font_lock = threading.Lock()


def render_content_pdf(data):
    import arabic_reshaper
    from bidi.algorithm import get_display
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Flowable, SimpleDocTemplate, Spacer

    path = Path(get_settings().pdf_font_path)
    if not path.is_file():
        raise AppError("PDF_FONT_UNAVAILABLE", "Install the configured Unicode PDF font", 503)
    font_name = "Pivot-" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    with _font_lock:
        if font_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font_name, str(path)))
    fonts = [font_name]
    fallback = Path(get_settings().pdf_fallback_font_path)
    if fallback.is_file():
        fallback_name = "Pivot-" + hashlib.sha256(str(fallback).encode()).hexdigest()[:12]
        with _font_lock:
            if fallback_name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(fallback_name, str(fallback)))
        fonts.append(fallback_name)
    glyph_maps = {name: pdfmetrics.getFont(name).face.charToGlyph for name in fonts}
    glyphs = set().union(*(set(chars) for chars in glyph_maps.values()))
    unsupported = set()
    reshaper = arabic_reshaper.ArabicReshaper(configuration={"delete_harakat": False})

    def safe_text(value):
        result = []
        for char in str(value):
            code = ord(char)
            if char in "\n\t" or (code in glyphs and unicodedata.category(char) != "Cf"):
                result.append(char)
            else:
                unsupported.add(f"U+{code:04X}")
                result.append(f"[U+{code:04X}]")
        return "".join(result)

    def visual(text):
        return get_display(reshaper.reshape(text))

    def runs(text):
        from itertools import groupby

        def choose(char):
            return next((name for name in fonts if ord(char) in glyph_maps[name]), font_name)

        return [(name, "".join(chars)) for name, chars in groupby(text, choose)]

    def text_width(text, size):
        return sum(pdfmetrics.stringWidth(value, name, size) for name, value in runs(text))

    class TextBlock(Flowable):
        def __init__(self, text, size=10, lines=None, color=colors.HexColor("#202434")):
            super().__init__()
            self.text, self.size, self.lines, self.color = text, size, lines, color
            self.leading = size * 1.6

        def wrap(self, width, height):
            self.width = width
            if self.lines is None:
                self.lines = []
                for paragraph in self.text.split("\n"):
                    line = ""
                    rtl = next(
                        (
                            unicodedata.bidirectional(c) in {"R", "AL"}
                            for c in paragraph
                            if unicodedata.bidirectional(c) in {"R", "AL", "L"}
                        ),
                        False,
                    )
                    # Wrap logical text first, then shape/reorder each physical line.
                    for word in paragraph.split():
                        candidate = (line + " " + word).strip()
                        if text_width(visual(candidate), self.size) <= width:
                            line = candidate
                            continue
                        if line:
                            self.lines.append((visual(line), rtl))
                            line = ""
                        for char in word:
                            if line and text_width(visual(line + char), self.size) > width:
                                self.lines.append((visual(line), rtl))
                                line = ""
                            line += char
                    self.lines.append((visual(line), rtl))
            self.height = len(self.lines) * self.leading
            return width, self.height

        def split(self, width, height):
            self.wrap(width, height)
            count = int(height // self.leading)
            if count <= 0:
                return []
            return [
                TextBlock("", self.size, self.lines[:count], self.color),
                TextBlock("", self.size, self.lines[count:], self.color),
            ]

        def draw(self):
            self.canv.setFillColor(self.color)
            self.canv.setFont(font_name, self.size)
            for i, (line, rtl) in enumerate(self.lines):
                y = self.height - (i + 1) * self.leading + self.size * 0.35
                x = self.width - text_width(line, self.size) if rtl else 0
                for name, text in runs(line):
                    self.canv.setFont(name, self.size)
                    self.canv.drawString(x, y, text)
                    x += pdfmetrics.stringWidth(text, name, self.size)

    def block(value, size=10, heading=False):
        result = TextBlock(safe_text(value), size)
        result.keepWithNext = heading
        return result

    story = [
        block("PIVOT | CONTENT PACKAGE", 18),
        Spacer(1, 12),
        block(f"Saved version {data['version']} | {data['section']}"),
        block(f"Idea: {data['idea_id']}"),
        block(f"Saved: {data['saved_at']}"),
        Spacer(1, 16),
    ]

    def append(value, depth=0):
        if isinstance(value, dict):
            if {"start_seconds", "end_seconds", "role", "text"} <= value.keys():
                story.extend(
                    [
                        Spacer(1, 6),
                        block(
                            f"{value['start_seconds']}-{value['end_seconds']}s | {value['role'].upper()}",
                            10,
                            True,
                        ),
                        block(value["text"]),
                    ]
                )
                return
            for key, item in value.items():
                story.extend(
                    [
                        Spacer(1, 7),
                        block(str(key).replace("_", " ").title(), 12 if depth == 0 else 10, True),
                    ]
                )
                append(item, depth + 1)
        elif isinstance(value, list):
            for index, item in enumerate(value, 1):
                if isinstance(item, (dict, list)):
                    append(item, depth + 1)
                else:
                    story.append(block(f"{index}. {item}"))
        else:
            story.append(block("Unknown" if value is None else value))

    append(data["content"])
    if unsupported:
        story.extend(
            [
                Spacer(1, 12),
                block("Font note", 12),
                block(
                    "Unsupported glyphs are displayed as Unicode code points. The attached source.json preserves every original character."
                ),
            ]
        )
    raw = BytesIO()

    def footer(canvas, doc):
        canvas.setFont(font_name, 8)
        canvas.setFillColor(colors.HexColor("#686C7D"))
        canvas.drawString(
            44, 25, f"Pivot | saved version {data['version']} | exact source.json attached"
        )
        canvas.drawRightString(A4[0] - 44, 25, str(doc.page))

    SimpleDocTemplate(
        raw,
        pagesize=A4,
        leftMargin=44,
        rightMargin=44,
        topMargin=40,
        bottomMargin=42,
        invariant=1,
        title="Pivot saved content package",
        author="Pivot",
    ).build(story, onFirstPage=footer, onLaterPages=footer)
    original = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    writer = PdfWriter(clone_from=PdfReader(BytesIO(raw.getvalue())))
    writer.add_attachment("source.json", original)
    writer.add_metadata(
        {
            "/PivotSourceSHA256": hashlib.sha256(original).hexdigest(),
            "/PivotVersion": str(data["version"]),
        }
    )
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
