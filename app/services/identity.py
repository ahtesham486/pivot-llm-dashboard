"""Correctable identity and explicit creator controls; no performance inference."""

import hashlib
import json
from datetime import timedelta
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent, IngestedPost
from app.models.entities import InstagramAccount, now, uid
from app.schemas.identity import IdentityInference, SubjectAudit
from app.services.engine_policy import aware, fingerprint

VERSION = "creator-identity-v1"
ADVICE_VOICE = "Concise professional content strategist: concrete observation, what to keep, a short actionable next step, and explicit uncertainty. Distinct from creator-facing script tone."
DEFAULT_OVERLAYS = {
    "food": ["food", "recipe", "ingredient", "dish", "restaurant", "cooking", "biryani", "khana"],
    "health": ["medical", "medicine", "diagnosis", "treatment", "cure", "dosage"],
    "finance": ["investment", "trading", "guaranteed return", "loan"],
    "legal": ["legal advice", "lawsuit", "contract law"],
}


async def account(db, user_id):
    row = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not row:
        raise AppError("IG_DISCONNECTED", "Connect Instagram first", 409)
    return row


async def latest(db, user_id, kind, identity=None):
    identity = identity or await account(db, user_id)
    return await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == kind,
            EngineEvent.data["provider_user_id"].as_string() == identity.ig_user_id,
            EngineEvent.data["account_id"].as_string() == identity.id,
        )
        .order_by(EngineEvent.created_at.desc(), EngineEvent.id.desc())
        .limit(1)
    )


async def record(db, user_id, kind, data, identity=None):
    identity = identity or await account(db, user_id)
    row = EngineEvent(
        user_id=user_id,
        kind=kind,
        event_key=kind + ":" + uid(),
        subject_id=identity.id,
        data={
            **data,
            "account_id": identity.id,
            "provider_user_id": identity.ig_user_id,
            "schema_version": VERSION,
        },
    )
    db.add(row)
    await db.flush()
    return row


async def day_context(db, user_id):
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    base = profile.data if profile else {}
    zone = ZoneInfo(profile.timezone if profile else "UTC")
    day = str(now().astimezone(zone).date())
    identity = await account(db, user_id)
    row = await latest(db, user_id, "creator_day_preference", identity)
    values = (
        row.data
        if row and row.data.get("day") == day and row.data.get("timezone") == str(zone)
        else base
    )
    minutes = values.get("time_available_minutes", 30)
    ambition = values.get("ambition", "consistent")
    history = (
        await db.scalars(
            select(EngineEvent)
            .where(
                EngineEvent.user_id == user_id,
                EngineEvent.kind == "creator_effort_feedback",
                EngineEvent.data["account_id"].as_string() == identity.id,
                EngineEvent.data["provider_user_id"].as_string() == identity.ig_user_id,
                EngineEvent.created_at >= now() - timedelta(days=30),
            )
            .order_by(EngineEvent.created_at.desc())
            .limit(100)
        )
    ).all()
    distinct: dict[str, EngineEvent] = {}
    for item in history:
        distinct.setdefault(item.data.get("idea_id", item.id), item)
    history = list(distinct.values())
    medians = {
        tier: median([r.data["actual_minutes"] for r in history if r.data["tier"] == tier])
        for tier in ["quick", "standard", "pro"]
        if any(r.data["tier"] == tier for r in history)
    }
    minimum = {"quick": 5, "standard": 30, "pro": 120}
    eligible = [
        tier
        for tier in minimum
        if minutes >= max(minimum[tier], medians.get(tier, minimum[tier]))
        and not (tier == "pro" and ambition == "consistent")
    ]
    return {
        "day": day,
        "timezone": str(zone),
        "ambition": ambition,
        "time_available_minutes": minutes,
        "eligible_execution_tiers": eligible or ["quick"],
        "preferred_execution_tier": (eligible or ["quick"])[-1],
        "suggested_daily_mix": [
            "quick" if "quick" in eligible else (eligible or ["quick"])[0],
            "standard" if "standard" in eligible else (eligible or ["quick"])[0],
            (eligible or ["quick"])[-1],
        ],
        "historical_budget_fit_available": bool(eligible),
        "effort_history": {
            "basis": "creator_reported_not_measured",
            "sample_count": len(history),
            "median_minutes_by_tier": medians,
        },
        "viral_outcome_guaranteed": False,
        "scope": "current_creator_local_day",
    }


async def set_day(db, user_id, body):
    context = await day_context(db, user_id)
    await record(
        db,
        user_id,
        "creator_day_preference",
        {"day": context["day"], "timezone": context["timezone"], **body.model_dump()},
    )
    return await day_context(db, user_id)


async def effective_profile(db, user_id):
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    data = dict(profile.data) if profile else {}
    connected = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not connected:
        return data
    day = await day_context(db, user_id)
    correction = await latest(db, user_id, "identity_correction", connected)
    inferred = await latest(db, user_id, "creator_identity", connected)
    data.update(
        ambition=day["ambition"],
        time_available_minutes=day["time_available_minutes"],
        execution_policy=day,
    )
    data["confirmed_identity"] = correction.data["values"] if correction else {}
    if "tone" in data["confirmed_identity"]:
        data["tone"] = "; ".join(data["confirmed_identity"]["tone"])
    data["observed_identity"] = [
        row
        for row in (inferred.data.get("observations", []) if inferred else [])
        if row["kind"] != "inferred_constraint"
    ]
    data["product_advice_voice"] = ADVICE_VOICE
    from app.services.niches import latest_mix

    data["observed_niche_mix"] = await latest_mix(db, user_id)
    return data


async def refresh(db, user_id, run_id=None):
    from app.services.generation import GenerationService
    from app.services.llm import LLMClient
    from app.services.niches import latest_mix

    identity = await account(db, user_id)
    evidence = await GenerationService(db, user_id, run_id).evidence("own")
    from app.services.niches import refresh_mix

    mix = (
        await refresh_mix(db, user_id, run_id)
        if any(
            item.get("qualification") != "creator_supplied_identity_context"
            and not item.get("pattern_guard")
            for item in evidence
        )
        else await latest_mix(db, user_id)
    )
    sources = []
    biography = identity.profile.get("biography") or identity.profile.get("bio")
    if biography:
        sources.append({"id": "profile:biography", "text": biography, "modality": "profile_text"})
    for item in evidence:
        if item.get("qualification") == "creator_supplied_identity_context" or item.get(
            "pattern_guard"
        ):
            continue
        text = "\n".join(str(v) for v in [item.get("caption"), item.get("transcript")] if v)
        if text:
            sources.append(
                {"id": item["id"], "text": text[:6000], "modality": "transcript_or_caption"}
            )
        visual = item.get("content_observations")
        if item.get("format") in {"static", "carousel"} and visual:
            sources.append(
                {
                    "id": item["id"] + ":visual",
                    "text": json.dumps(visual, ensure_ascii=False),
                    "modality": "image_observations",
                }
            )
    bounded = []
    remaining = 32000
    for item in sources:
        excerpt = item["text"][: min(4000, remaining)]
        if excerpt:
            bounded.append(
                {**item, "text": excerpt, "excerpted": len(excerpt) != len(item["text"])}
            )
            remaining -= len(excerpt)
        if remaining <= 0:
            break
    source = {"sources": bounded}
    from app.services.foundation_controls import routed_models
    from app.services.llm import PROMPTS

    client = LLMClient(db, user_id, run_id)
    models, route_version = await routed_models(
        db, "classification", client._models_for("creator_identity")
    )
    provenance = {
        "model_candidates": models,
        "route_version": route_version,
        "schema_digest": fingerprint(IdentityInference.model_json_schema()),
        "prompt_digest": hashlib.sha256(
            (PROMPTS / "creator_identity.v1.md").read_bytes()
            + (PROMPTS / "system.v1.md").read_bytes()
        ).hexdigest(),
    }
    digest = fingerprint([source, provenance])
    previous = await latest(db, user_id, "creator_identity", identity)
    if previous and previous.data.get("source_fingerprint") == digest:
        return {"id": previous.id, **previous.data, "reused": True}
    if source["sources"]:
        started = now()
        try:
            inferred = await client.generate("creator_identity", source, IdentityInference)
            inferred = IdentityInference.model_validate(
                inferred.model_dump(), context={"source": source}
            )
        except AppError as exc:
            # Fail-safe, not fail-the-job: creator_identity is one input
            # to the ENGINE job, not the job itself. Live failure Dec 4
            # 2026, job 90b89de7: identity failed 4x on one grounded
            # quote/visual rule and the whole ENGINE job died with
            # LLM_INVALID_OUTPUT after 70s, even though analysis and
            # niche_mix had already succeeded. Keep the previous
            # identity when there is one; otherwise use empty
            # observations with a limitation and let the job continue.
            # The schema validator is unchanged and still rejects
            # ungrounded observations when called directly.
            import structlog

            structlog.get_logger().warning(
                "creator_identity_fallback",
                error_code=getattr(exc, "code", None),
                previous_available=previous is not None,
            )
            if previous:
                return {"id": previous.id, **previous.data, "reused": True}
            inferred = IdentityInference(
                observations=[],
                limitations=[
                    "Creator identity could not be grounded from the supplied sources; no observations were used."
                ],
            )
        from app.services.analysis_provenance import call_provenance

        provenance.update(await call_provenance(db, user_id, run_id, "creator_identity", started))
    else:
        inferred = IdentityInference(
            observations=[],
            limitations=["No permitted analyzed content or biography is available."],
        )
    row = await record(
        db,
        user_id,
        "creator_identity",
        {
            "observations": inferred.model_dump()["observations"],
            "limitations": inferred.limitations,
            "source_fingerprint": digest,
            "source_ids": [s["id"] for s in bounded],
            "provenance": provenance,
            "source_sampling": "owned_recent_content_bounded_to_32000_characters",
            "confidence_calibrated": False,
            "constraints_confirmed_automatically": False,
            "niche_mix": mix,
        },
    )
    return {"id": row.id, **row.data}


async def identity_view(db, user_id):
    from app.services.constraints import confirmed_constraints

    identity = await account(db, user_id)
    inferred = await latest(db, user_id, "creator_identity", identity)
    corrected = await latest(db, user_id, "identity_correction", identity)
    subjects = await latest(db, user_id, "protected_subjects", identity)
    from app.services.niches import latest_mix

    return {
        "version": corrected.data["version"] if corrected else 0,
        "inferred": inferred.data
        if inferred
        else {"observations": [], "limitations": ["Identity analysis has not run."]},
        "creator_confirmed": corrected.data["values"] if corrected else {},
        "current_niche_mix": await latest_mix(db, user_id),
        "constraints": await confirmed_constraints(db, user_id),
        "protected_subjects": subjects.data if subjects else {"version": 0, "subjects": []},
        "correction_requested": not corrected
        and (
            not inferred
            or not inferred.data.get("observations")
            or any(o["confidence"] in {"low", "unknown"} for o in inferred.data["observations"])
        ),
        "visual_video_identity_verified": False,
        "confidence_calibrated": False,
        "account_id": identity.id,
        "provider_user_id": identity.ig_user_id,
    }


async def correct(db, user_id, body):
    previous = await latest(db, user_id, "identity_correction")
    version = previous.data["version"] if previous else 0
    if version != body.expected_version:
        raise AppError("IDENTITY_CONFLICT", "Reload Creator DNA before correcting", 409)
    values = {**(previous.data["values"] if previous else {}), **body.values}
    await record(
        db,
        user_id,
        "identity_correction",
        {
            "version": version + 1,
            "values": values,
            "provenance": "explicit_creator_confirmation",
            "performance_proof": False,
        },
    )
    return await identity_view(db, user_id)


async def set_subjects(db, user_id, body):
    previous = await latest(db, user_id, "protected_subjects")
    version = previous.data["version"] if previous else 0
    if version != body.expected_version:
        raise AppError("SUBJECT_VERSION_CONFLICT", "Reload protected subjects", 409)
    await record(
        db,
        user_id,
        "protected_subjects",
        {
            "version": version + 1,
            "subjects": [s.model_dump() for s in body.subjects],
            "provenance": "explicit_creator_confirmation",
        },
    )
    return await identity_view(db, user_id)


async def fingerprint_view(db, user_id):
    from app.services.niches import latest_mix

    identity = await account(db, user_id)
    mix = await latest_mix(db, user_id)
    profile = await effective_profile(db, user_id)
    observations = await identity_view(db, user_id)
    posts = (
        await db.scalars(
            select(IngestedPost)
            .where(
                IngestedPost.user_id == user_id,
                IngestedPost.account_id == identity.id,
                IngestedPost.provider_user_id == identity.ig_user_id,
            )
            .order_by(IngestedPost.published_at.desc())
            .limit(1000)
        )
    ).all()
    active = [p for p in posts if p.data.get("availability") == "active"]
    timestamps = sorted(aware(p.published_at).timestamp() for p in active)
    cadence = (
        median([(b - a) / 86400 for a, b in zip(timestamps, timestamps[1:])])
        if len(timestamps) > 1
        else None
    )
    data = {
        "biography": identity.profile.get("biography"),
        "niche_mix": mix,
        "creator_declared_niches": profile.get("content_areas", []),
        "identity": observations,
        "cadence": {
            "sample_count": len(active),
            "median_interval_days": cadence,
            "basis": "observed_publication_intervals_not_optimal_frequency",
        },
        "audience": {"followers": identity.profile.get("followers_count"), "demographics": None},
        "leader_tier": profile.get("leader_tier"),
        "correction_requested": observations["correction_requested"]
        or not mix
        or any(
            (row.get("model_confidence") in {"low", "unknown"} or row["category"] == "unclassified")
            and row["source_id"] not in mix.get("creator_confirmed_categories", {})
            for row in (mix or {}).get("assignments", [])
        ),
        "confidence_calibrated": False,
    }
    return {**data, "fingerprint": fingerprint(data)}


async def leader_profile(db, user_id):
    from app.services.niches import latest_mix

    profile = await effective_profile(db, user_id)
    mix = await latest_mix(db, user_id)
    if mix:
        profile["content_areas"] = [
            r["category"] for r in mix["distribution"] if r["category"] != "unclassified"
        ] or profile.get("content_areas", [])
        profile["niche_weights"] = {
            r["category"]: r["share_percent"]
            for r in mix["distribution"]
            if r["category"] != "unclassified"
        }
    return profile


def resolve_profile(profiles, niches):
    normalized = {key.casefold(): value for key, value in profiles.items()}
    for niche in niches:
        label = niche.casefold()
        choices = (
            [label]
            if label in normalized
            else [
                key
                for key, value in normalized.items()
                if label in [a.casefold() for a in value.get("aliases", [])]
            ]
        )
        if not choices and "/" in label and label.split("/")[0] in normalized:
            choices = [label.split("/")[0]]
        if len(choices) != 1:
            continue
        key = choices[0]
        chain, seen = key, set()
        guidance: list[str] = []
        while chain in normalized and chain not in seen:
            seen.add(chain)
            guidance = normalized[chain].get("guidance", []) + guidance
            chain = (normalized[chain].get("parent") or "").casefold()
        return {
            "name": key,
            "guidance": guidance,
            "parent": normalized[key].get("parent"),
            "uncertainty_fallback": key != label,
            "statistical_confidence": None,
        }
    return {"name": "universal", "uncertainty_fallback": True, "statistical_confidence": None}


def risk_niches(profile, profiles):
    mix = profile.get("observed_niche_mix")
    if not mix:
        return profile.get("content_areas", [])
    result = []
    for row in mix.get("distribution", []):
        name = row["category"]
        if name == "unclassified":
            continue
        supported = any(
            label["category"] == name
            and (
                label.get("model_confidence") in {"medium", "high"}
                or label["source_id"] in mix.get("creator_confirmed_categories", {})
            )
            for label in mix.get("assignments", [])
        )
        result.append(
            name
            if supported
            else profiles.get(name, {}).get("parent")
            or (name.split("/")[0] if "/" in name else "universal")
        )
    return result or ["universal"]


def content_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(
            content_text(v)
            for k, v in value.items()
            if k not in {"evidence", "references", "why_it_will_work"}
        )
    if isinstance(value, list):
        return "\n".join(content_text(v) for v in value)
    return ""


async def generation_policy(db, user_id, content=None):
    from app.services.foundation_controls import configuration

    profile = await effective_profile(db, user_id)
    row = await configuration(db, "identity-risk-policy")
    configured = row.data if row else {}
    if row:
        from app.schemas.identity import RiskPolicy

        try:
            RiskPolicy.model_validate({"expected_version": row.version, **configured})
        except ValueError:
            raise AppError(
                "RISK_POLICY_INVALID",
                "Administrator review of the niche/risk policy is required",
                409,
            ) from None
    overlays = {**DEFAULT_OVERLAYS, **configured.get("overlays", {})}
    text = content_text(content or {})
    areas = " ".join(profile.get("content_areas", []))
    detected = [
        name
        for name, terms in overlays.items()
        if any(term.casefold() in (text + " " + areas).casefold() for term in terms)
    ]
    registry = (
        await latest(db, user_id, "protected_subjects")
        if await db.scalar(select(InstagramAccount.id).where(InstagramAccount.user_id == user_id))
        else None
    )
    return {
        "version": row.version if row else 0,
        "niche_profile": resolve_profile(
            configured.get("profiles", {}), risk_niches(profile, configured.get("profiles", {}))
        ),
        "active_risk_overlays": detected,
        "protected_subjects": registry.data["subjects"] if registry else [],
        "prohibited_phrases": configured.get("prohibited_phrases", {}),
        "product_advice_voice": ADVICE_VOICE,
        "creator_tone": profile.get("confirmed_identity", {}).get("tone", profile.get("tone")),
        "execution_policy": profile.get("execution_policy"),
        "persistent_constraints": profile.get("constraints", []),
        "temporary_steering_is_persistent": False,
    }


async def enforce_subjects(db, user_id, content, llm, *, allowed=None):
    policy = await generation_policy(db, user_id, content)
    text = content_text(content)
    if len(text) > 100000:
        raise AppError(
            "SUBJECT_AUDIT_TOO_LARGE",
            "Split the content into bounded reviews; partial subject checks are not treated as complete",
            422,
        )
    for overlay in policy["active_risk_overlays"]:
        if any(
            phrase.casefold() in text.casefold()
            for phrase in policy["prohibited_phrases"].get(overlay, [])
        ):
            raise AppError(
                "RISK_POLICY_CONFLICT",
                "Content conflicts with the configured risk overlay",
                422,
                overlay=overlay,
            )
    permitted = allowed if allowed is not None else policy["protected_subjects"]
    source = {
        "content_text": text,
        "persistent_constraints": policy["persistent_constraints"],
        "protected_subjects": permitted,
    }
    result = await llm.generate("subject_audit", source, SubjectAudit)
    result = SubjectAudit.model_validate(result.model_dump(), context={"source": source})
    if result.constraint_conflicts:
        raise AppError(
            "PERSISTENT_CONSTRAINT_CONFLICT",
            "The output conflicts with a confirmed constraint; explicitly change the constraint or revise the content",
            409,
            constraints=[c.constraint for c in result.constraint_conflicts],
        )
    policy["active_risk_overlays"] = sorted(
        set(policy["active_risk_overlays"]) | {s.category for s in result.risk_signals}
    )
    for overlay in policy["active_risk_overlays"]:
        if any(
            phrase.casefold() in text.casefold()
            for phrase in policy["prohibited_phrases"].get(overlay, [])
        ):
            raise AppError(
                "RISK_POLICY_CONFLICT",
                "Content conflicts with a content-derived risk overlay",
                422,
                overlay=overlay,
            )
    food_kinds = {"dish", "ingredient", "recipe", "venue"}
    if any(m.kind in food_kinds for m in result.mentions) and not permitted:
        raise AppError(
            "SUBJECT_CONFIRMATION_REQUIRED",
            "Confirm the named dishes, ingredients, recipes or venues before food generation",
            409,
        )
    names = {(s["kind"], s["name"].strip().casefold()) for s in permitted}
    checked_kinds = food_kinds | {s["kind"] for s in permitted}
    unsupported = [
        m.name
        for m in result.mentions
        if m.kind in checked_kinds and (m.kind, m.name.strip().casefold()) not in names
    ]
    # Uncertainty alone is common with free models and must not block Daily 3.
    # Only hard-stop when a concrete unconfirmed subject was inventoried.
    if unsupported:
        raise AppError(
            "PROTECTED_SUBJECT_REVIEW_REQUIRED",
            "A named subject is unconfirmed; revise or explicitly confirm it",
            409,
            unconfirmed_subjects=unsupported,
        )
    return {
        "screening": "source_quoted_subject_inventory",
        "mentions": result.model_dump()["mentions"],
        "risk_overlays": policy["active_risk_overlays"],
        "uncertainty": bool(result.uncertainty),
        "guarantee": False,
    }
