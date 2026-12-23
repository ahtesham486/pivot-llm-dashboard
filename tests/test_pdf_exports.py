import hashlib
import json
import os
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.core.config import get_settings
from app.services.pdf_exports import render_content_pdf
from tests.conftest import register
from tests.test_engine import idea_seed
from tests.test_pipeline import IDEA


@pytest.fixture
def pdf_font(monkeypatch):
    candidates = [
        Path(os.getenv("PDF_FONT_PATH", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")),
        Path(
            "C:/Users/Builtin Soft/.cache/codex-runtimes/codex-primary-runtime/dependencies/native/poppler/Library/share/fonts/DejaVuSans.ttf"
        ),
    ]
    font = next((path for path in candidates if path.is_file()), None)
    assert font, "Configure PDF_FONT_PATH to run PDF acceptance tests"
    monkeypatch.setenv("PDF_FONT_PATH", str(font))
    if Path("C:/Windows/Fonts/arial.ttf").exists():
        monkeypatch.setenv("PDF_FALLBACK_FONT_PATH", "C:/Windows/Fonts/arial.ttf")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_pdf_is_deterministic_with_verbatim_multilingual_source_and_long_text(pdf_font):
    data = {
        "idea_id": "synthetic",
        "version": 2,
        "section": "full",
        "saved_at": "2026-11-03T00:00:00Z",
        "content": {
            "hook": "اپنے نوٹس محفوظ کریں",
            "caption": "<script>alert('text only')</script> 🚀",
            "script": ["A long production instruction " * 50] * 12,
        },
        "evidence_snapshot": {},
    }
    first = render_content_pdf(data)
    assert first == render_content_pdf(data)
    reader = PdfReader(BytesIO(first))
    source = reader.attachments["source.json"][0]
    assert json.loads(source) == data
    assert reader.metadata["/PivotSourceSHA256"] == hashlib.sha256(source).hexdigest()
    assert len(reader.pages) > 1
    assert "A long production instruction" in "\n".join(
        page.extract_text() for page in reader.pages
    )


async def test_pdf_api_exports_selected_old_version_without_model_and_checks_owner(
    harness, pdf_font, monkeypatch
):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)

    async def no_model(*args, **kwargs):
        raise AssertionError("Saved exports must never generate content")

    monkeypatch.setattr("app.services.llm.LLMClient.generate", no_model)
    changed = await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, "Idempotency-Key": "pdf-new-caption"},
        json={"expected_version": 1, "changes": {"caption": "Changed latest caption"}},
    )
    assert changed.status_code == 200
    path = f"/api/v1/content-ideas/{idea}/export?version=1&format=pdf"
    result = await client.get(path, headers=headers)
    assert result.status_code == 200, result.text[:100] if result.status_code != 200 else ""
    assert result.headers["content-type"] == "application/pdf"
    assert result.headers["cache-control"] == "private, no-store"
    source = json.loads(PdfReader(BytesIO(result.content)).attachments["source.json"][0])
    assert source["version"] == 1 and source["content"] == IDEA
    assert (await client.get(path, headers=headers)).content == result.content
    other, _ = await register(client, "other-pdf")
    assert (await client.get(path, headers=other)).status_code == 404
