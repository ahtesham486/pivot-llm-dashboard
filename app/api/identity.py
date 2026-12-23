from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.models.entities import ContentIdea, now
from app.schemas.foundations import StrictInput
from app.schemas.identity import (
    DayPreference,
    IdentityCorrection,
    IdentityView,
    NicheCorrection,
    RiskPolicy,
    SubjectDerivative,
    SubjectRegistry,
)
from app.schemas.inputs import JobAccepted
from app.services import identity

router = APIRouter(tags=["Creator Identity"])


@router.patch("/creator/niche-mix/corrections", response_model=IdentityView)
async def correct_niches(
    body: NicheCorrection, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.niches import correct_mix

    async def write():
        return {"data": await correct_mix(db, user.id, body)}

    return await mutation(
        request, db, user.id, "identity:niche-correction", key, body.model_dump(), write
    )


@router.get("/creator/day-preference", response_model=IdentityView)
async def day(user: CurrentUser, db: DB):
    return {"data": await identity.day_context(db, user.id)}


@router.put("/creator/day-preference", response_model=IdentityView)
async def set_day(body: DayPreference, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        return {"data": await identity.set_day(db, user.id, body)}

    return await mutation(request, db, user.id, "identity:day", key, body.model_dump(), write)


class EffortFeedback(StrictInput):
    confirmed: Literal[True]
    idea_id: str
    tier: Literal["quick", "standard", "pro"]
    actual_minutes: int = Field(ge=1, le=480)


@router.post("/creator/day-preference/feedback", response_model=IdentityView)
async def feedback(body: EffortFeedback, user: CurrentUser, db: DB, request: Request, key: Key):
    await owned(db, ContentIdea, body.idea_id, user.id)

    async def write():
        await identity.record(
            db,
            user.id,
            "creator_effort_feedback",
            {**body.model_dump(), "basis": "creator_reported", "observed_at": now().isoformat()},
        )
        return {"data": await identity.day_context(db, user.id)}

    return await mutation(request, db, user.id, "identity:effort", key, body.model_dump(), write)


@router.get("/creator/identity", response_model=IdentityView)
async def view(user: CurrentUser, db: DB):
    return {"data": await identity.identity_view(db, user.id)}


@router.get("/creator/identity-policy", response_model=IdentityView)
async def current_policy(user: CurrentUser, db: DB):
    return {"data": await identity.generation_policy(db, user.id)}


@router.post("/creator/identity/refresh", status_code=202, response_model=JobAccepted)
async def refresh(user: CurrentUser, db: DB, request: Request, key: Key):
    await identity.account(db, user.id)
    return await engine_job(request, db, user.id, "identity_refresh", {}, key)


@router.patch("/creator/identity", response_model=IdentityView)
async def correct(body: IdentityCorrection, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        return {"data": await identity.correct(db, user.id, body)}

    return await mutation(
        request, db, user.id, "identity:correction", key, body.model_dump(), write
    )


@router.put("/creator/protected-subjects", response_model=IdentityView)
async def subjects(body: SubjectRegistry, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        return {"data": await identity.set_subjects(db, user.id, body)}

    return await mutation(request, db, user.id, "identity:subjects", key, body.model_dump(), write)


@router.get("/creator/niche-fingerprint", response_model=IdentityView)
async def fingerprint(user: CurrentUser, db: DB):
    return {"data": await identity.fingerprint_view(db, user.id)}


@router.get("/creator/leader-relevance", response_model=IdentityView)
async def relevance(user: CurrentUser, db: DB):
    from app.services.entitlements import configuration
    from app.services.leaders import LeaderCatalogue, rank_screened_leaders

    catalogue = await configuration(db, "leader_catalogue")
    account = await identity.account(db, user.id)
    profile = await identity.leader_profile(db, user.id)
    candidates = LeaderCatalogue.model_validate(catalogue.data).leaders if catalogue else []
    ranked = rank_screened_leaders(candidates, profile, account.username)
    return {
        "data": {
            "matches": [
                {"rank": i + 1, "tier": r.tier, "fit": fit}
                for i, (_, r, fit) in enumerate(ranked[:20])
            ],
            "basis": "screened_niche_overlap_and_tier_fit_not_probability",
            "catalogue_version": catalogue.version if catalogue else None,
            "insufficient_supply": not ranked,
            "leader_identities_hidden": True,
            "tier_selection_required": profile.get("leader_tier") is None,
        }
    }


@router.post("/content-ideas/{idea_id}/subject-derivative", response_model=IdentityView)
async def derivative(
    idea_id: str, body: SubjectDerivative, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.versions import VersionService

    async def write():
        service = VersionService(db, user.id)
        idea, state = await service.state(idea_id)
        service.check(state, body.expected_version)
        previous = state.metadata_json.get("subject_derivative")
        payload = {
            "subjects": [s.model_dump() for s in body.subjects],
            "parent_version": state.current_version,
            "provenance": "explicit_creator_subject_change",
            "requires_content_revision": True,
        }
        state.metadata_json = {**state.metadata_json, "subject_derivative": payload}
        # The authorization is immutable and separate; original package/version is untouched.
        event = await identity.record(
            db,
            user.id,
            "subject_derivative_authorized",
            {"idea_id": idea_id, **payload, "supersedes": previous},
        )
        return {
            "data": {"authorization_id": event.id, **payload, "original_content_unchanged": True}
        }

    return await mutation(
        request, db, user.id, "identity:derivative:" + idea_id, key, body.model_dump(), write
    )


@router.put(
    "/admin/identity/risk-policy", response_model=IdentityView, dependencies=[Depends(admin_access)]
)
async def policy(body: RiskPolicy, user: CurrentUser, db: DB):
    from app.services.foundation_controls import write_configuration

    row = await write_configuration(
        db,
        "identity-risk-policy",
        body.model_dump(exclude={"expected_version"}),
        body.expected_version,
    )
    await db.commit()
    return {"data": {"version": row.version, "policy": row.data}}
