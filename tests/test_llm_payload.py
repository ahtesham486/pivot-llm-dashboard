from app.schemas.normalized import ReelNormalized
from app.services.llm import extract_json_object
from app.services.llm_payload import compact_analysis_payload, compact_reel
from app.services.metrics import _hook_text


def test_extract_json_from_fences():
    raw = 'Sure.\n```json\n{"a": 1}\n```\n'
    assert extract_json_object(raw) == '{"a": 1}'


def test_compact_reel_truncates_transcript_and_comments():
    reel = {
        "shortcode": "ABC",
        "title": "t",
        "caption": "c" * 900,
        "transcript": "word " * 800,
        "latest_comments": [{"text": "x" * 300, "likes_count": 1} for _ in range(20)],
        "hashtags": [f"h{i}" for i in range(30)],
        "likes_count": 10,
    }
    out = compact_reel(reel, transcript_chars=100, caption_chars=50, max_comments=3)
    assert len(out["transcript"]) <= 100
    assert len(out["caption"]) <= 50
    assert out["caption_truncated"] and out["transcript_truncated"]
    assert len(out["latest_comments"]) == 3
    assert len(out["hashtags"]) == 12


def test_compact_analysis_drops_creator_reel_dump():
    data = {
        "influencers": [
            {
                "profile": {"username": "x"},
                "metrics": {"hooks": [{"shortcode": "A", "text": "z" * 500}]},
                "reels": [{"shortcode": "A", "transcript": "hello " * 400}],
            }
        ],
        "creator": {
            "metrics": {"reels_count": 10},
            "analysis": {"themes": []},
            "reels": [{"shortcode": f"R{i}", "transcript": "long"} for i in range(10)],
        },
    }
    out = compact_analysis_payload(data, transcript_chars=80)
    assert "reels" not in out["creator"] or out["creator"].get("sample_reels")
    assert len(out["creator"]["sample_reels"]) == 3
    assert len(out["influencers"][0]["metrics"]["hooks"][0]["text"]) <= 220


def test_hook_text_truncates_single_line_transcript():
    reel = ReelNormalized(
        shortcode="ABC",
        url="https://www.instagram.com/reel/ABC/",
        transcript=("x" * 500),
    )
    text = _hook_text(reel, limit=50)
    assert text is not None
    assert len(text) <= 50
