"""Slice E: media/carousel/story completion (F058/F065/F011/F032/F059/F064/
F095/F096/F105/F108/F109/F110). ffmpeg is present in the VM, so a real tiny
two-scene video is generated; vision LLM stays key-gated/unavailable here."""

import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from app.api.completion_media import router
from app.main import app
from app.services import completion_media as svc
from tests.conftest import register

if not any(getattr(r, "path", "").startswith("/media-completion") for r in app.routes):
    app.include_router(router)

FFMPEG = shutil.which("ffmpeg")


def make_video(path):
    # 1s red + 1s blue => one hard scene cut near t=1s.
    subprocess.run(
        [
            FFMPEG,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=160x284:d=1:r=10",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x284:d=1:r=10",
            "-filter_complex",
            "[0][1]concat=n=2:v=1:a=0",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        timeout=60,
    )


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")
async def test_video_pipeline_frames_scenes_pacing_honest_vision(tmp_path):
    video = tmp_path / "tiny.mp4"
    make_video(video)
    result = await svc.analyze_video_path(
        None,
        "u1",
        video,
        allow_external=False,
        transcript_segments=[
            {"start_seconds": 0, "end_seconds": 1, "text": "Stop making this mistake?"},
            {"start_seconds": 1.2, "end_seconds": 2, "text": "Follow me and save this"},
        ],
    )
    assert result["coverage"] == "partial"  # no vision consent => not full
    c = result["components"]
    assert c["frames"]["source"] == "ffmpeg_scene" and len(c["frames"]["value"]) >= 2
    assert all("path" not in f for f in c["frames"]["value"])  # temp cleaned
    assert c["duration_seconds"]["value"] == pytest.approx(2.0, abs=0.3)
    cuts = c["scenes"]["value"]["scene_cut_timestamps"]
    assert cuts and abs(cuts[0] - 1.0) < 0.35
    assert c["scenes"]["source"] == "ffmpeg_scene"
    assert c["pacing"]["value"]["cuts_per_minute"] > 0
    assert c["ocr"]["source"] == "unavailable"  # never fabricated
    assert c["visible_actions"]["source"] == "unavailable"
    assert c["hook"]["source"] == "heuristic"
    assert "Follow" in c["cta"]["value"]["text"]
    assert c["speech_pacing"]["value"]["words_per_minute"] > 0


async def test_missing_video_and_no_ffmpeg_are_honest_unavailable(tmp_path, monkeypatch):
    r = await svc.analyze_video_path(None, "u1", tmp_path / "nope.mp4")
    assert r["status"] == "unavailable" and r["reason"] == "video_file_absent"
    monkeypatch.setattr(svc, "resolve_ffmpeg", lambda settings=None: None)
    present = tmp_path / "x.mp4"
    present.write_bytes(b"not a video")
    r = await svc.analyze_video_path(None, "u1", present)
    assert r["reason"] == "ffmpeg_unavailable"
    assert r["components"]["scenes"]["source"] == "unavailable"


def test_scene_cut_parser_and_transcript_empty():
    stderr = "x pts_time:0.0 y\npts_time:1.5\npts_time:1.55\npts_time:3.0"
    assert svc.parse_scene_cuts(stderr) == [1.5, 3.0]
    assert svc.transcript_facts([])["hook"]["source"] == "unavailable"


def test_carousel_enums_calibration_contrast_conjunction():
    slide = svc.classify_slide({"visible_text": "Follow for more tips"}, position=3, total=3)
    assert slide["features"]["role"]["value"] == "cta"
    assert slide["features"]["cta_placement"]["value"] == "last"
    assert slide["features"]["contrast"]["value"] == "unknown"  # not invented
    assert set(svc.CAROUSEL_FEATURE_ENUMS) >= {"role", "text_density", "contrast"}

    cal = svc.calibrate_features(
        [
            {"predicted": {"role": "hook", "confidence": 0.9}, "gold": {"role": "hook"}},
            {"predicted": {"role": "teach", "confidence": 0.6}, "gold": {"role": "cta"}},
        ]
    )
    assert cal["per_field"]["role"]["accuracy"] == 0.5
    assert cal["confidence_calibrated"] is False

    con = svc.contrast_test(
        [10, 12, 11, 13], [4, 5, 6, 5], label_a="hook_first", label_b="teach_first"
    )
    assert con["difference"] > 0 and con["cohens_d"] > 1
    assert con["causal_claim"] is False
    assert svc.contrast_test([1], [2, 3])["status"] == "insufficient_data"

    posts = [{"features": {"role": "hook", "density": "low"}, "outcome": 20}] * 4 + [
        {"features": {"role": "teach", "density": "high"}, "outcome": 5}
    ] * 4
    conj = svc.conjunction_learning(posts, min_support=3)
    top = conj["conjunctions"][0]
    assert top["support"] == 4 and top["lift"] > 0 and "role=hook" in top["conjunction"]


def test_source_media_feasibility_semantic_distribution_adaptations():
    src = svc.source_media_analysis(
        [
            {"visible_text": "3 mistakes killing your reach?"},
            {"visible_text": "Fix one: post a clear hook first every single time now"},
        ]
    )
    assert src["roles"][0] == "hook" and "no_cta_slide_detected" in src["gaps"]

    feas = svc.production_feasibility(
        {
            "shots": ["a"],
            "locations": ["home"],
            "available_minutes": 30,
            "estimated_minutes": 90,
            "needs_other_people": True,
        }
    )
    assert feas["tier"] != "ready" and "people_not_confirmed" in feas["blockers"]

    sem = svc.semantic_checks(
        {
            "topic": "sourdough starter feeding",
            "script": "feed your starter daily",
            "keywords": ["sourdough starter", "crypto trading"],
            "hashtags": ["#sourdough", "#sourdough", "bad tag!"],
            "alt_text": "image of bread",
            "visible_description": "loaf on wooden board",
            "on_screen_text": " ".join(["word"] * 15),
            "location": "",
        }
    )
    assert "duplicate_hashtags" in sem["issues"]
    assert "alt_text_not_grounded_in_visible_description" in sem["issues"]
    assert sem["checks"]["keywords"]["ungrounded"] == ["crypto trading"]

    dist = svc.distribution_support({"hook": "Stop doing this", "mature_patterns": []})
    assert dist["evidence_tier"] == "general" and dist["cover_options"]
    dist2 = svc.distribution_support(
        {
            "hook": "x",
            "mature_patterns": [
                {
                    "name": "send-to-friend",
                    "sample_size": 30,
                    "qualified": True,
                    "share_rate": 0.2,
                    "share_trigger": "Send to a baker",
                }
            ],
        }
    )
    assert dist2["evidence_tier"] == "mature_own_patterns"

    gen = svc.adaptations({"platform": "tiktok"})
    assert gen["evidence_tier"] == "C_general"
    assert gen["duration_seconds"]["source"] == "unavailable"
    assert gen["native_adaptation"]["aspect"] == "9:16"
    own = svc.adaptations(
        {"own_sample_size": 40, "own_median_duration_seconds": 37, "own_best_posting_time": "18:00"}
    )
    assert own["evidence_tier"] == "A_own_mature"
    assert own["duration_seconds"]["value"] == 37


def test_dna_schedule_next_run_and_render_contains_data():
    nxt = svc.next_monthly_run(1, after=datetime(2026, 12, 13, tzinfo=timezone.utc))
    assert (nxt.year, nxt.month, nxt.day) == (2027, 1, 1)
    snap = {
        "month": "2026-12",
        "captured_at": "2026-12-01T09:00:00+00:00",
        "profile": {"content_areas": ["sourdough", "baking"], "tone": "warm <b>"},
    }
    svg = svc.render_snapshot_svg(snap)
    assert svg.startswith("<svg") and "sourdough" in svg and "2026-12" in svg
    assert "<b>" not in svg  # escaped
    assert "sourdough" in svc.render_snapshot_html(snap)


async def test_api_story_dna_carousel_children_and_persistence(harness):
    client, factory, _ = harness
    headers, _ = await register(client)

    for _ in range(5):
        r = await client.post(
            "/media-completion/stories/insights",
            headers=headers,
            json={"pattern": "poll", "views": 100, "exits": 10, "replies": 5},
        )
        assert r.status_code == 201, r.text
        assert r.json()["completion_rate"] == 0.9
    r = await client.get("/media-completion/stories/patterns", headers=headers)
    assert r.json()["guidance_tier"] == "own_story_evidence"
    assert r.json()["patterns"][0]["mean_completion_rate"] == 0.9

    r = await client.post(
        "/media-completion/dna/schedule", headers=headers, json={"day_of_month": 1}
    )
    assert r.status_code == 201 and r.json()["next_run_at"]
    r = await client.post(
        "/media-completion/dna/run-due",
        headers=headers,
        json={"profile_data": {"content_areas": ["fitness"]}},
    )
    assert r.status_code == 201 and r.json()["status"] == "captured"
    record_id = r.json()["record_id"]
    again = await client.post(
        "/media-completion/dna/run-due",
        headers=headers,
        json={"profile_data": {"content_areas": ["other"]}},
    )
    assert again.json()["status"] == "already_captured"  # monthly idempotent
    r = await client.get(f"/media-completion/dna/snapshots/{record_id}/render", headers=headers)
    assert r.status_code == 200 and "fitness" in r.text
    assert "image/svg+xml" in r.headers["content-type"]

    r = await client.post(
        "/media-completion/carousel/children",
        headers=headers,
        json={
            "expected_count": 3,
            "children": [
                {"position": 1, "media_type": "IMAGE", "visible_text": "Why your hooks fail?"},
                {"position": 3, "media_type": "VIDEO"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["missing_positions"] == [2] and body["complete"] is False
    video_child = body["children"][1]
    assert video_child["status"] == "unavailable"  # no upload supplied, honest

    r = await client.post(
        "/media-completion/carousel/classify",
        headers=headers,
        json={"slides": [{"visible_text": "Hello"}]},
    )
    assert r.status_code == 200 and "role" in r.json()["enums"]
    # unauthenticated is rejected
    assert (await client.get("/media-completion/stories/patterns")).status_code == 401
