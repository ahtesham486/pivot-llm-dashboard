"""Pivot v4 slice C: F013/F040 visual execution, F058 baseline batch,
F059 OCR/actions/scenes, F064 video carousel children without upload_id.

ffmpeg is present in the VM (real tiny video generated); vision is mocked
(env/key-gated live path untested without keys); tesseract is absent, so a
fake executable covers the local-OCR path and absence covers unavailable.
"""

import os
import shutil
import stat
import subprocess
from datetime import timedelta
from io import BytesIO

import pytest
from sqlalchemy import select

from app.api.v4_media import router
from app.main import app
from app.models.engine import MediaUpload, Publication, SourceEvidence
from app.models.entities import User, now
from app.models.platform import PlatformContent
from app.services import completion_media as cm
from app.services import v4_media as svc
from tests.conftest import register

if not any(getattr(r, "path", "").startswith("/media-v4") for r in app.routes):
    app.include_router(router)

FFMPEG = shutil.which("ffmpeg")
META_URL = "https://scontent.cdninstagram.com/v/t50.2886-16/clip.mp4?oh=abc"


def make_video(path):
    subprocess.run(
        [FFMPEG, "-nostdin", "-v", "error", "-y",
         "-f", "lavfi", "-i", "color=c=red:s=160x284:d=1:r=10",
         "-f", "lavfi", "-i", "color=c=blue:s=160x284:d=1:r=10",
         "-filter_complex", "[0][1]concat=n=2:v=1:a=0",
         "-pix_fmt", "yuv420p", str(path)],
        check=True, timeout=60,
    )
    return path


def fake_vision_fact():
    frame = {
        "timestamp_seconds": 0.0,
        "facts": {
            "asset_key": "k", "media_kind": "photo",
            "visible_text": [{"text": "Stop making this mistake", "confidence": "high"},
                             {"text": "Follow for daily tips", "confidence": "high"}],
            "cta_text": "Follow for daily tips",
            "focal_position": "center", "text_density": "low", "contrast": "high",
            "hierarchy": ["headline"], "visible_subjects": ["woman holding phone"],
            "inferred_purpose": "teach",
            "observations": ["woman holding phone and pointing at camera"],
            "limitations": [], "watermark_assessment": "not_checkable", "marks": [],
        },
    }
    return cm.fact(
        {"frames": [frame], "ocr_text": ["Stop making this mistake", "Follow for daily tips"],
         "visible_subjects": ["woman holding phone"],
         "cta_texts": ["Follow for daily tips"]},
        "vision_model", basis="mocked_image_facts", frames_analysed=1,
    )


@pytest.fixture
def mock_vision(monkeypatch):
    async def _fake(db, user_id, frames, allow_external):
        if not allow_external:
            return cm.unavailable("external_analysis_not_consented")
        return fake_vision_fact()

    monkeypatch.setattr(cm, "vision_frame_facts", _fake)


# ---------------------------------------------------------------- F013/F040
@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_f040_visual_execution_scored_from_mocked_vision(tmp_path, mock_vision, monkeypatch):
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video = make_video(tmp_path / "clip.mp4")
    result = await svc.brief_visual_execution(
        None, "u1",
        {"hook": "Stop making this mistake", "on_screen_text": "Stop making this mistake",
         "cta": "Follow for daily tips", "subject": "woman holding phone",
         "focal_position": "center", "text_density": "low", "contrast": "high"},
        video_path=video, allow_external=True, persist=False,
    )
    assert result["feature"] == "F040"
    assert result["visual_execution_verified"] is True
    assert result["verification_basis"] == "vision_model_frames"
    assert result["visual_execution_score"] >= 90
    assert result["coverage"] == 1.0
    assert result["elements"]["hook_frame"]["status"] == "match"
    assert result["elements"]["composition"]["score"] == 1.0
    assert result["fallback"] is None


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_f013_no_vision_no_ocr_honest_unavailable_plus_not_visual_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video = make_video(tmp_path / "clip.mp4")
    result = await svc.draft_visual_execution(
        None, "u1",
        {"hook": "Stop making this mistake", "subject": "woman"},
        video_path=video, allow_external=False, persist=False,
        transcript_text="Stop making this mistake today",
    )
    assert result["feature"] == "F013"
    assert result["visual_execution_score"] is None  # never fabricated
    assert result["visual_execution_verified"] is False
    assert result["elements"]["subject"]["status"] == "unavailable"
    assert result["fallback"]["method"] == "not_visual_lexical_fallback"
    assert result["fallback"]["visual_execution_verified"] is False
    assert result["fallback"]["score"] > 0


def test_visual_match_partial_coverage_and_no_expectations():
    vision, ocr = fake_vision_fact(), cm.unavailable("tesseract_not_installed;x")
    match = svc.score_visual_match({"hook": "Stop making this mistake", "contrast": "low"},
                                   vision, ocr)
    assert match["elements"]["hook_frame"]["score"] == 1.0
    assert match["elements"]["contrast"]["score"] == 0.0  # vision says high
    assert match["coverage"] == 1.0
    empty = svc.score_visual_match({"unrelated": "x"}, vision, ocr)
    assert empty["score"] is None and empty["reason"] == "no_visual_expectations_in_draft_or_brief"
    nested = svc.extract_expectations({"visual_brief": {"hook": "H", "shot_list": [{"subject": "s"}]}})
    assert nested["hook_text"] == "H" and len(nested["shot_list"]) == 1


async def test_visual_execution_untrusted_url_rejected_not_scraped():
    result = await svc.brief_visual_execution(
        None, "u1", {"hook": "x"}, media_url="https://example.com/clip.mp4", persist=False)
    assert result["status"] == "unavailable" and result["reason"] == "UNTRUSTED_MEDIA_HOST"
    assert svc.classify_media_url(META_URL) == "meta_cdn"
    assert svc.classify_media_url("https://api.apify.com/v2/key-value-stores/x/records/y") \
        == "apify_host"
    assert svc.classify_media_url("http://scontent.cdninstagram.com/x.mp4") == "invalid"


# --------------------------------------------------------------------- F059
@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_f059_local_ocr_via_fake_tesseract_and_scenes(tmp_path, monkeypatch):
    if os.name == "nt":
        fake = tmp_path / "tesseract.cmd"
        fake.write_text("@echo off\necho Stop making this mistake\necho Follow for tips\n")
    else:
        fake = tmp_path / "tesseract"
        fake.write_text("#!/bin/sh\necho 'Stop making this mistake'\necho 'Follow for tips'\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("TESSERACT_PATH", str(fake))
    video = make_video(tmp_path / "clip.mp4")
    result = await svc.analyze_video_enriched(
        None, "u1", video, allow_external=False,
        transcript_segments=[{"start_seconds": 0, "end_seconds": 1,
                              "text": "Stop making this mistake?"}],
    )
    c = result["components"]
    assert c["ocr"]["source"] == "local_ocr"
    assert "Stop making this mistake" in c["ocr"]["value"]["ocr_text"]
    assert c["hook"]["source"] == "local_ocr"  # first-frame OCR hook
    assert c["cta"]["source"] == "local_ocr"
    assert c["visible_actions"]["source"] == "unavailable"  # no vision consent
    scenes = c["scenes"]["value"]["scenes"]
    assert c["scenes"]["source"] == "ffmpeg_scene" and len(scenes) >= 2
    assert scenes[0]["start_seconds"] == 0.0 and scenes[-1]["end_seconds"] > 1.5
    assert result["visual_verified"] is True
    assert result["visual_verification_basis"] == "local_ocr_frames"


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_f059_actions_structured_from_vision_and_ocr_unavailable(
    tmp_path, mock_vision, monkeypatch
):
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video = make_video(tmp_path / "clip.mp4")
    result = await svc.analyze_video_enriched(None, "u1", video, allow_external=True)
    c = result["components"]
    assert result["coverage"] == "full"
    assert c["ocr"]["source"] == "vision_model"  # vision OCR fallback
    actions = c["visible_actions"]
    assert actions["source"] == "vision_model"
    assert actions["value"]["visible_subjects"] == ["woman holding phone"]
    assert any("pointing" in p for p in actions["value"]["action_phrases"])
    assert c["cta"]["source"] == "vision_model"

    monkeypatch.setattr(cm, "resolve_ffmpeg", lambda settings=None: None)
    no_ffmpeg = await svc.analyze_video_enriched(None, "u1", video)
    assert no_ffmpeg["reason"] == "ffmpeg_unavailable"
    assert no_ffmpeg["components"]["ocr"]["source"] == "unavailable"


def test_f059_ocr_pipeline_unavailable_reasons():
    import asyncio

    ocr = asyncio.run(svc.ocr_frames([], cm.unavailable("vision_model_key_not_configured")))
    assert ocr["source"] == "unavailable" and "vision_model_key_not_configured" in ocr["reason"]
    actions = svc.actions_from_vision(cm.unavailable("external_analysis_not_consented"))
    assert actions["source"] == "unavailable"


# --------------------------------------------------------------------- F058
async def test_f058_enumerate_and_batch_partial_failure(harness, tmp_path, monkeypatch):
    client, factory, _ = harness
    headers, _ = await register(client)
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video_bytes = make_video(tmp_path / "clip.mp4").read_bytes() if FFMPEG else b""
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(SourceEvidence(
            user_id=user.id, platform="instagram", lane="own", external_id="ev1",
            format="reel", data={"media_url": META_URL, "transcript": "hello hook"},
            eligible=True))
        db.add(PlatformContent(
            user_id=user.id, platform="instagram", external_id="pc1", lane="own",
            format="reel", source_path="official", coverage="metadata_only", data={}))
        db.add(Publication(
            user_id=user.id, platform_post_id="pub1", verified=False,
            published_at=now(), baseline={}, data={"format": "reel"}))
        db.add(SourceEvidence(
            user_id=user.id, platform="instagram", lane="own", external_id="ev2",
            format="reel",
            data={"downloaded_video_url": "https://api.apify.com/v2/x/y"}, eligible=True))
        await db.commit()
        user_id = user.id

    async def fake_fetch(url, *, video=True, acquisition=None):
        assert svc.classify_media_url(url) == "meta_cdn"
        return BytesIO(video_bytes), "video/mp4", "official_meta"

    monkeypatch.setattr(svc, "fetch_approved_media", fake_fetch)
    async with factory() as db:
        candidates = await svc.enumerate_baseline_candidates(db, user_id)
        kinds = {c["external_id"]: c["access"]["kind"] for c in candidates}
        assert kinds["ev1"] == "stored_meta_cdn_url"
        assert kinds["pc1"] == "none"
        assert kinds["pub1"] == "publication_unverified"
        assert kinds["ev2"] in {"apify_downloaded_url", "apify_download_gated_off"}
        batch = await svc.analyze_baseline_videos(db, user_id, concurrency=2)
    assert batch["requested"] == len(candidates) == 4
    by_ext = {r["external_id"]: r for r in batch["results"]}
    if FFMPEG:
        assert by_ext["ev1"]["coverage"] == "partial"  # frames/scenes, no vision
        assert by_ext["ev1"]["record_id"]
    assert by_ext["pc1"]["coverage"] == "none"
    assert by_ext["pc1"]["reason"] == "no_approved_media_path_in_stored_evidence"
    assert by_ext["pub1"]["reason"].startswith("publication_ownership_unverified")
    assert batch["coverage_counts"]["none"] >= 2  # partial failure honest
    assert "bounded_concurrency_2" in batch["execution"]

    r = await client.get("/media-v4/baseline-candidates", headers=headers)
    assert r.status_code == 200 and r.json()["count"] == 4
    r = await client.get("/media-v4/capabilities", headers=headers)
    assert r.status_code == 200 and "ffmpeg" in r.json()
    assert (await client.get("/media-v4/capabilities")).status_code == 401


def test_f058_locator_extraction_and_apify_gate(monkeypatch):
    assert svc.extract_media_locator({"media": {"videoUrl": META_URL}})["url"] == META_URL
    assert svc.extract_media_locator({"caption": "no url"}) is None
    access = svc._candidate_access({"downloaded_video_url": "https://api.apify.com/v2/x"})
    assert access["kind"] in {"apify_downloaded_url", "apify_download_gated_off"}
    assert svc._candidate_access({"media_url": "https://evil.example/x.mp4"})["kind"] \
        == "untrusted_stored_url"
    assert svc.max_concurrency(99) == 8 and svc.max_concurrency(0) == 1


# --------------------------------------------------------------------- F064
@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_f064_video_child_from_stored_url_without_upload(harness, tmp_path, monkeypatch):
    client, factory, _ = harness
    headers, _ = await register(client)
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video_bytes = make_video(tmp_path / "clip.mp4").read_bytes()

    async def fake_fetch(url, *, video=True, acquisition=None):
        return BytesIO(video_bytes), "video/mp4", "official_meta"

    monkeypatch.setattr(svc, "fetch_approved_media", fake_fetch)
    r = await client.post(
        "/media-v4/carousel/children", headers=headers,
        json={"expected_count": 3, "children": [
            {"position": 1, "media_type": "IMAGE", "visible_text": "Why hooks fail?"},
            {"position": 3, "media_type": "VIDEO", "media_url": META_URL},
        ]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["missing_positions"] == [2] and body["complete"] is False
    assert [c["position"] for c in body["children"]] == [1, 3]  # order preserved
    video_child = body["children"][1]
    assert video_child["status"] == "partial"  # analysed without upload_id
    assert video_child["analysis"]["components"]["frames"]["source"] == "ffmpeg_scene"
    assert video_child["acquisition"].startswith("stored_media_url")


async def test_f064_video_child_untrusted_url_and_no_media_honest(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    r = await client.post(
        "/media-v4/carousel/children", headers=headers,
        json={"children": [
            {"position": 1, "media_type": "VIDEO", "media_url": "https://example.com/x.mp4"},
            {"position": 2, "media_type": "VIDEO"},
        ]})
    assert r.status_code == 201, r.text
    children = r.json()["children"]
    assert children[0]["status"] == "unavailable"
    assert children[0]["analysis"]["reason"] == "UNTRUSTED_MEDIA_HOST"
    assert children[1]["status"] == "unavailable"


async def test_f064_publication_native_manifest_children(harness, tmp_path, monkeypatch):
    client, factory, _ = harness
    await register(client)
    monkeypatch.setenv("TESSERACT_PATH", "/nonexistent/tesseract")
    video_bytes = make_video(tmp_path / "clip.mp4").read_bytes() if FFMPEG else b""

    async def fake_manifest(db, user_id, publication_id):
        return None, None, {
            "parent_id": "123", "complete": True,
            "order_basis": "provider_children_response_order",
            "assets": [
                {"position": 1, "id": "a1", "media_type": "IMAGE", "media_url": None},
                {"position": 2, "id": "a2", "media_type": "VIDEO", "media_url": META_URL},
            ],
        }

    async def fake_fetch(url, *, video=True, acquisition=None):
        return BytesIO(video_bytes), "video/mp4", "official_meta"

    monkeypatch.setattr("app.services.native_visual.native_manifest", fake_manifest)
    monkeypatch.setattr(svc, "fetch_approved_media", fake_fetch)
    async with factory() as db:
        user = await db.scalar(select(User))
        result = await svc.carousel_children_v4(db, user.id, publication_id="pub-x")
    assert result["order_basis"] == "provider_children_response_order"
    assert [c["position"] for c in result["children"]] == [1, 2]
    assert result["children"][1]["native_child_id"] == "a2"
    if FFMPEG:
        assert result["children"][1]["status"] == "partial"


async def test_api_visual_execution_brief_unavailable_without_media(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    r = await client.post(
        "/media-v4/visual-execution/brief", headers=headers,
        json={"expectation": {"hook": "Stop"}, "transcript_text": "Stop now"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["feature"] == "F040" and body["visual_execution_verified"] is False
    assert body["fallback"]["method"] == "not_visual_lexical_fallback"
    # upload persistence path: expired upload is honest unavailable
    async with factory() as db:
        user = await db.scalar(select(User))
        upload = MediaUpload(user_id=user.id, storage_key="x.mp4", mime_type="video/mp4",
                             size_bytes=1, fingerprint="f",
                             expires_at=now() - timedelta(days=1), data={})
        db.add(upload)
        await db.commit()
        upload_id = upload.id
    r = await client.post(
        "/media-v4/visual-execution/draft", headers=headers,
        json={"expectation": {"hook": "Stop"}, "upload_id": upload_id})
    assert r.json()["reason"] == "UPLOAD_EXPIRED"
