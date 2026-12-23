"""Native ordered acquisition feeding the same owned image-understanding pipeline."""

import asyncio
import hashlib

import httpx
from sqlalchemy import select
from starlette.datastructures import Headers, UploadFile

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import MediaUpload, Publication
from app.models.entities import InstagramAccount, now
from app.schemas.vision import VisualReviewInput
from app.services.engine_policy import aware
from app.services.instagram import InstagramService
from app.services.media_fetch import fetch_meta_image
from app.services.uploads import save_upload, upload_path
from app.services.vision import review_images


async def native_manifest(db, user_id, publication_id):
    publication = await owned(db, Publication, publication_id, user_id)
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account or aware(account.expires_at) <= now():
        raise AppError("IG_DISCONNECTED", "Connect an active Instagram account", 409)
    if (
        not publication.verified
        or publication.data.get("account_id") != account.id
        or publication.data.get("provider_user_id") != account.ig_user_id
    ):
        raise AppError(
            "PUBLICATION_OWNERSHIP_UNVERIFIED",
            "Verify this native post through your authorized media listing",
            409,
        )
    if publication.data.get("availability") == "removed":
        raise AppError("POST_REMOVED", "This native post is no longer available", 410)
    return (
        publication,
        account,
        await InstagramService().media_assets(account, publication.platform_post_id),
    )


async def review_native(db, user_id, run_id, publication_id):
    publication, account, manifest = await native_manifest(db, user_id, publication_id)
    metadata = [
        {key: asset.get(key) for key in ["position", "id", "media_type"]}
        for asset in manifest["assets"]
    ]
    if not manifest["complete"]:
        return {
            "status": "provider_listing_incomplete",
            "children": metadata,
            "model_calls": 0,
            "learning_eligible": False,
            "alternative": "Supply the complete ordered assets through /visual-reviews",
        }
    uploads = []
    positions = []
    unavailable = []
    for asset in manifest["assets"]:
        if asset.get("media_type") != "IMAGE":
            unavailable.append(
                {
                    "position": asset["position"],
                    "reason": "video_visual_analysis_deferred_or_unsupported_type",
                }
            )
            continue
        url = asset.get("media_url")
        if not url:
            unavailable.append(
                {"position": asset["position"], "reason": "native_image_url_unavailable"}
            )
            continue
        try:
            stream, mime = await asyncio.wait_for(fetch_meta_image(url), timeout=60)
            digest = hashlib.sha256(stream.getvalue()).hexdigest()
            cached = await db.scalar(
                select(MediaUpload)
                .where(
                    MediaUpload.user_id == user_id,
                    MediaUpload.fingerprint == digest,
                    MediaUpload.expires_at > now(),
                    MediaUpload.data["acquisition"].as_string() == "meta_owned_media",
                    MediaUpload.data["native_child_id"].as_string() == str(asset["id"]),
                    MediaUpload.data["meta_account_id"].as_string() == account.id,
                )
                .limit(1)
            )
            if cached and upload_path(cached.storage_key).is_file():
                row = cached
            else:
                row = await save_upload(
                    db,
                    user_id,
                    UploadFile(
                        stream, filename="native-image", headers=Headers({"content-type": mime})
                    ),
                )
                row.data = {
                    "acquisition": "meta_owned_media",
                    "meta_account_id": account.id,
                    "parent_publication_id": publication.id,
                    "native_child_id": str(asset["id"]),
                    "native_position": asset["position"],
                }
                await db.commit()
            uploads.append(row.id)
            positions.append(asset["position"])
        except (AppError, httpx.HTTPError, OSError, TimeoutError) as exc:
            unavailable.append(
                {
                    "position": asset["position"],
                    "reason": exc.code
                    if isinstance(exc, AppError)
                    else "native_media_transport_unavailable",
                }
            )
    if not uploads:
        return {
            "status": "no_accessible_images",
            "children": metadata,
            "unavailable": unavailable,
            "learning_eligible": False,
            "model_calls": 0,
            "alternative": "Use owned image uploads or the existing transcript-only video workflow",
        }
    result = await review_images(
        db,
        user_id,
        run_id,
        VisualReviewInput(
            format="static" if len(metadata) == 1 else "carousel",
            upload_ids=uploads,
            source_positions=positions,
            expected_count=len(metadata),
            allow_external_analysis=True,
        ),
    )
    result.update(
        source_parent_id=manifest["parent_id"],
        native_children=metadata,
        unavailable=unavailable,
        completeness_provenance="native_provider_children_manifest",
        order_basis=manifest["order_basis"],
    )
    from app.models.engine import EngineEvent

    saved = await db.get(EngineEvent, result["review_id"])
    saved.data = {key: value for key, value in result.items() if key != "review_id"}
    await db.flush()
    return result
