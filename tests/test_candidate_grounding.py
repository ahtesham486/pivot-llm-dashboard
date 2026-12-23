from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.schemas.engine import CandidateBatch
from app.services.llm import output_contract


def batch():
    return {
        "lane": "own",
        "candidates": [
            {
                "title": f"Original concept {i}",
                "angle": "A practical explanation",
                "hook": "Try this",
                "outline": ["Explain", "Demonstrate"],
                "cta": "Save",
                "category": "topic",
                "rationale": "Observed source mechanism",
                "evidence": [{"source_id": "actual", "metric": "views", "value": 100}],
                "fits": {"reel": "strong", "carousel": "acceptable", "static": "weak"},
            }
            for i in range(3)
        ],
    }


@pytest.mark.parametrize("problem", ["source", "metric", "lane"])
def test_candidate_grounding_enters_model_repair_boundary(problem):
    data = deepcopy(batch())
    if problem == "source":
        data["candidates"][1]["evidence"][0]["source_id"] = "invented"
    elif problem == "metric":
        data["candidates"][1]["evidence"][0]["value"] = 999
    else:
        data["lane"] = "trend"
    with pytest.raises(ValidationError):
        CandidateBatch.model_validate(
            data,
            context={
                "source": {"lane": "own", "evidence": [{"id": "actual", "metrics": {"views": 100}}]}
            },
        )


def test_candidate_provider_schema_constrains_source_and_lane():
    schema = output_contract(CandidateBatch, {"lane": "leader", "evidence": [{"id": "safe"}]})
    assert schema["properties"]["lane"]["const"] == "leader"
    assert schema["$defs"]["Citation"]["properties"]["source_id"]["enum"] == ["safe"]
