import json

from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent, IdeaVersion
from app.models.entities import InstagramAccount
from app.schemas.discovery import DiscoveryPackage
from app.services.engine_policy import fingerprint
from app.services.generation import GenerationService
from app.services.versions import VersionService


async def profile_discovery(db, user_id):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    creator = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    native = account.profile if account else {}
    supplied = creator.data if creator else {}
    override = await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "creator_discovery_fields",
            EngineEvent.data["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
            EngineEvent.data["account_id"].as_string() == (account.id if account else ""),
        )
        .order_by(EngineEvent.created_at.desc(), EngineEvent.id.desc())
        .limit(1)
    )
    if override:
        supplied = {**supplied, **override.data}
    fields = []
    for name, keys, supplied_key in (
        ("username", ("username",), "username"),
        ("display_name", ("name", "full_name"), "display_name"),
        ("biography", ("biography", "bio"), "biography"),
        ("website", ("website", "external_url"), "website"),
    ):
        if name == "display_name" and "display_name" not in supplied:
            supplied = {**supplied, "display_name": supplied.get("creator_name")}
        value = next((native[key] for key in keys if native.get(key)), None)
        confirmed_empty = value is None and any(
            native.get(key) == "" and key in native for key in keys
        )
        if name == "username" and account:
            value = account.username
        fields.append(
            {
                "field": name,
                "platform_value": value,
                "creator_supplied_value": supplied.get(supplied_key),
                "status": "available"
                if value
                else "confirmed_empty"
                if confirmed_empty
                else "unavailable_not_verified_empty",
                "action": "review_accuracy_and_niche_relevance"
                if value
                else "complete_field_in_instagram"
                if confirmed_empty
                else "confirm_field_in_instagram",
            }
        )
    return {
        "account_id": account.id if account else None,
        "fields": fields,
        "niches": supplied.get("content_areas", []),
        "niche_provenance": "creator_supplied",
        "creator_fields_updated_at": override.created_at.isoformat() if override else None,
        "platform_observed_at": native.get("_observed_at"),
        "search_rank": None,
        "discovery_gaps": [f["field"] for f in fields if f["status"] != "available"],
        "limitations": [
            "Missing API fields do not prove an empty Instagram profile field.",
            "No search-ranking or traffic telemetry is inferred.",
        ],
    }


async def content_discovery(db, user_id, run_id, idea_id, body):
    await VersionService(db, user_id).state(idea_id)
    version = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.user_id == user_id,
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.number == body.version,
        )
    )
    if not version:
        raise AppError("VERSION_NOT_FOUND", "Select an exact saved content version", 404)
    creator = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    source = {
        "texts": {
            "saved_content": json.dumps(version.data, ensure_ascii=False),
            "creator_niches": json.dumps(
                (creator.data if creator else {}).get("content_areas", []), ensure_ascii=False
            ),
        },
        "confirmed_location": body.confirmed_location,
        "visible_description": body.visible_description,
    }
    if body.visible_description:
        source["texts"]["creator_visible_description"] = body.visible_description
    key = "content-discovery:" + fingerprint(
        {"idea": idea_id, "version": body.version, "source": source, "schema": 1}
    )
    prior = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if prior:
        return {"discovery_id": prior.id, **prior.data}
    result = await GenerationService(db, user_id, run_id).llm.generate(
        "content_discovery", source, DiscoveryPackage
    )
    data = {
        "idea_id": idea_id,
        "version": body.version,
        "source_fingerprint": fingerprint(source),
        "suggestions": result.model_dump(),
        "image_description_provenance": "creator_supplied" if body.visible_description else None,
        "location_provenance": "creator_confirmed" if body.confirmed_location else None,
        "automatic_profile_changes": False,
    }
    event = EngineEvent(
        user_id=user_id, event_key=key, kind="content_discovery", subject_id=idea_id, data=data
    )
    db.add(event)
    await db.flush()
    return {"discovery_id": event.id, **data}
