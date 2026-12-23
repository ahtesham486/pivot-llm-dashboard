"""creator_identity grounding fix — Dec 4 2026 live failure, job 90b89de7.

DB llm_calls showed 3x "Identity observations need an exact owned source
quote" and 1x "Visual identity requires actual image observations".
The schema validator is deliberately NOT changed: direct validation of an
ungrounded observation must still raise (test_stage_three). This tests the
cleaning step that runs before validation, and the fail-safe in refresh().
"""

from app.schemas.identity import IdentityInference
from app.services.llm import ground_identity_observations


def _source():
    return {
        "sources": [
            {
                "id": "owned",
                "text": "Brief tutorial",
                "modality": "transcript_or_caption",
            },
            {
                "id": "owned:visual",
                "text": '[{"kind": "setting", "description": "bright kitchen"}]',
                "modality": "image_observations",
            },
        ]
    }


def test_grounding_keeps_exact_quote_and_visual_from_image():
    parsed = {
        "observations": [
            {
                "kind": "voice",
                "value": "Short explanations",
                "source_id": "owned",
                "quote": "Brief tutorial",
                "confidence": "medium",
            },
            {
                "kind": "visual_identity",
                "value": "bright kitchen",
                "source_id": "owned:visual",
                "quote": '[{"kind": "setting", "description": "bright kitchen"}]',
                "confidence": "medium",
            },
        ],
        "limitations": [],
    }
    kept, dropped = ground_identity_observations(parsed, _source())
    assert len(kept) == 2
    assert dropped == []
    # The cleaned output must still pass the strict validator.
    IdentityInference.model_validate(
        {"observations": kept, "limitations": []}, context={"source": _source()}
    )


def test_grounding_drops_paraphrased_quote_and_transcript_visual():
    parsed = {
        "observations": [
            {
                "kind": "voice",
                "value": "Short explanations",
                "source_id": "owned",
                "quote": "not observed",
                "confidence": "medium",
            },
            {
                "kind": "visual_identity",
                "value": "bright kitchen",
                "source_id": "owned",
                "quote": "Brief tutorial",
                "confidence": "medium",
            },
            {
                "kind": "voice",
                "value": "Short explanations",
                "source_id": "owned",
                "quote": "Brief tutorial",
                "confidence": "medium",
            },
        ],
        "limitations": [],
    }
    kept, dropped = ground_identity_observations(parsed, _source())
    assert len(kept) == 1
    assert kept[0]["quote"] == "Brief tutorial"
    assert [d["reason"] for d in dropped] == [
        "quote is not an exact substring of its source text",
        "visual_identity requires an image_observations source",
    ]
    assert [d["index"] for d in dropped] == [0, 1]
    IdentityInference.model_validate(
        {"observations": kept, "limitations": []}, context={"source": _source()}
    )


def test_grounding_drops_unknown_source_id():
    parsed = {
        "observations": [
            {
                "kind": "voice",
                "value": "x",
                "source_id": "invented",
                "quote": "Brief tutorial",
                "confidence": "medium",
            }
        ],
        "limitations": [],
    }
    kept, dropped = ground_identity_observations(parsed, _source())
    assert kept == []
    assert dropped[0]["reason"] == "unknown source_id"


def test_grounding_empty_when_nothing_is_grounded():
    kept, dropped = ground_identity_observations(
        {"observations": [], "limitations": []}, _source()
    )
    assert kept == [] and dropped == []
    IdentityInference.model_validate(
        {"observations": [], "limitations": ["none"]}, context={"source": _source()}
    )
