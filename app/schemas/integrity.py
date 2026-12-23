from typing import Literal

from pydantic import BaseModel


class IntegrityMark(BaseModel):
    asset_key: str
    kind: str
    name: str
    region: str
    evidence: str
    confidence: str
    disposition: Literal[
        "own_brand_not_violation",
        "potential_platform_watermark",
        "review_uncertain_mark",
        "other_brand_not_platform_violation",
    ]


class IntegrityView(BaseModel):
    review_id: str
    watermark_status: Literal[
        "not_checkable",
        "potential_platform_watermark",
        "no_platform_watermark_observed",
        "review_needed",
    ]
    marks: list[IntegrityMark]
    repeated_asset_keys: list[str]
    originality_status: Literal["not_checkable"]
    automatic_penalty: Literal[False]
    limitations: list[str]
