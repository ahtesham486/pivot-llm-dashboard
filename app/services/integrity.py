from collections import Counter
from datetime import datetime

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent
from app.models.entities import InstagramAccount, now
from app.services.engine_policy import aware
from app.services.vision import image_uploads


def image_integrity(assets, own_brands, complete=True):
    own = {str(name).strip().lstrip("@").casefold() for name in own_brands if name}
    checked = 0
    marks = []
    keys = []
    for asset in assets:
        facts = asset.get("facts", {})
        key = asset.get("asset_key") or facts.get("asset_key")
        if key:
            keys.append(key)
        if facts.get("watermark_assessment") != "checked":
            continue
        checked += 1
        for mark in facts.get("marks", []):
            name = mark["name"].strip().lstrip("@").casefold()
            # A brand label by itself is never a platform-watermark violation.
            disposition = "other_brand_not_platform_violation"
            if mark["kind"] == "platform_watermark":
                disposition = (
                    "potential_platform_watermark"
                    if mark["confidence"] == "high"
                    else "review_uncertain_mark"
                )
            elif name in own:
                disposition = "own_brand_not_violation"
            elif mark["kind"] == "uncertain_mark":
                disposition = "review_uncertain_mark"
            marks.append(
                {
                    "asset_key": key,
                    **{
                        field: mark[field]
                        for field in ["kind", "name", "region", "evidence", "confidence"]
                    },
                    "disposition": disposition,
                }
            )
    status = (
        "not_checkable"
        if checked != len(assets) or not assets or not complete
        else "no_platform_watermark_observed"
    )
    if any(mark["disposition"] == "potential_platform_watermark" for mark in marks):
        status = "potential_platform_watermark"
    elif any(mark["disposition"] == "review_uncertain_mark" for mark in marks):
        status = "review_needed"
    return {
        "watermark_status": status,
        "marks": marks,
        "repeated_asset_keys": sorted(key for key, count in Counter(keys).items() if count > 1),
        "originality_status": "not_checkable",
        "automatic_penalty": False,
        "limitations": [
            "Image-model marks are observations requiring creator review, not calibrated violation verdicts.",
            "Own branding is not a platform watermark violation. A plain platform mention is not a watermark.",
            "No external originality corpus or rights proof is available. Exact repeated assets are not proof of plagiarism.",
            "Video watermark analysis remains outside the approved visual-video scope.",
        ],
    }


async def review_integrity(db, user_id, review_id):
    review = await owned(db, EngineEvent, review_id, user_id)
    if review.kind != "visual_result":
        raise AppError("NOT_FOUND", "Visual review not found", 404)
    if aware(datetime.fromisoformat(review.data["expires_at"])) <= now():
        raise AppError("VISUAL_SOURCE_EXPIRED", "Review source has expired", 410)
    await image_uploads(db, user_id, [asset["upload_id"] for asset in review.data["assets"]])
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    brands = [profile.data.get("creator_name"), profile.data.get("username")] if profile else []
    if account:
        brands.append(account.username)
    return {
        "review_id": review.id,
        **image_integrity(
            review.data["assets"], brands, review.data["status"] == "complete_supplied_sequence"
        ),
    }
