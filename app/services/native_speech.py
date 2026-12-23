"""Permitted native Reel audio fallback; no frames are decoded or sent to a model."""

from sqlalchemy import select
from starlette.datastructures import Headers, UploadFile

from app.core.errors import AppError
from app.models.engine import MediaUpload
from app.models.entities import now
from app.services.media_fetch import fetch_meta_video
from app.services.native_visual import native_manifest
from app.services.uploads import save_upload, transcribe, upload_path


async def native_speech(db, user_id, run_id, publication_id):
    from app.services.foundation_controls import configuration

    policy = await configuration(db, "speech-policy")
    if policy and policy.data["provider"] == "disabled":
        raise AppError("SPEECH_DISABLED", "Speech is disabled; supply a text transcript", 409)
    publication, account, manifest = await native_manifest(db, user_id, publication_id)
    if len(manifest["assets"]) != 1 or manifest["assets"][0].get("media_type") != "VIDEO":
        raise AppError("NATIVE_AUDIO_UNAVAILABLE", "Select a single authorized video asset", 409)
    asset = manifest["assets"][0]
    cached = await db.scalar(
        select(MediaUpload)
        .where(
            MediaUpload.user_id == user_id,
            MediaUpload.expires_at > now(),
            MediaUpload.data["acquisition"].as_string() == "meta_owned_media",
            MediaUpload.data["provider_user_id"].as_string() == account.ig_user_id,
            MediaUpload.data["native_child_id"].as_string() == str(asset["id"]),
        )
        .limit(1)
    )
    if cached and upload_path(cached.storage_key).is_file():
        upload = cached
    else:
        if not asset.get("media_url"):
            raise AppError("NATIVE_AUDIO_UNAVAILABLE", "Video has no permitted media locator", 409)
        stream, mime = await fetch_meta_video(asset["media_url"])
        upload = await save_upload(
            db,
            user_id,
            UploadFile(stream, filename="native-speech", headers=Headers({"content-type": mime})),
        )
        upload.data = {
            "acquisition": "meta_owned_media",
            "meta_account_id": account.id,
            "provider_user_id": account.ig_user_id,
            "parent_publication_id": publication.id,
            "native_child_id": str(asset["id"]),
            "purpose": "speech_only",
        }
        await db.commit()
    text, _ = await transcribe(db, user_id, upload.id, run_id)
    return text, {**upload.data["transcription"], "upload_id": upload.id}
