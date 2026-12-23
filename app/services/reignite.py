from datetime import datetime, timedelta

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import EngineEvent, IdeaState
from app.models.entities import ContentIdea, Reel, now
from app.schemas.reignite import ReigniteInput, ReignitePlan
from app.services.engine_policy import aware
from app.services.generation import GenerationService
from app.services.operations import finite_nonnegative
from app.services.planner import PlannerService
from app.services.trial_capabilities import trial_capabilities


async def winners(db, user_id, days, metric):
    rows = (
        await db.scalars(select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "self"))
    ).all()
    result = []
    for row in rows:
        try:
            timestamp = aware(datetime.fromisoformat(row.data["timestamp"].replace("Z", "+00:00")))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        value = row.data.get(metric)
        if timestamp < now() - timedelta(days=days) or not finite_nonnegative(value) or value <= 0:
            continue
        result.append(
            {
                "id": row.id,
                "shortcode": row.shortcode,
                "published_at": timestamp.isoformat(),
                "metric": metric,
                "value": value,
                "observed_at": row.data.get("acquired_at") or row.created_at.isoformat(),
                "evidence_class": "observed_top_post_not_proven_pattern",
            }
        )
    return {
        "items": sorted(result, key=lambda row: (-row["value"], row["id"]))[:50],
        "ranking_basis": "current_cumulative_counter_within_selected_publication_window",
        "performance_prediction": None,
        "limitations": [
            "Post ages differ; this is not a same-age D7 ranking or proof of causal success."
        ],
    }


async def generate_reignite(db, user_id, run_id, body: ReigniteInput):
    account = await PlannerService(db, user_id).account()
    source = await owned(db, Reel, body.winner_id, user_id)
    if source.owner_type != "self":
        raise AppError("OWN_WINNER_REQUIRED", "Select your own past post", 422)
    source_text = "\n".join(
        v for v in [source.data.get("caption"), source.data.get("transcript")] if v
    )
    if not source_text.strip():
        raise AppError(
            "WINNER_CONTENT_UNAVAILABLE",
            "Acquire the original caption or transcript before creating variations",
            409,
        )
    generator = GenerationService(db, user_id, run_id)
    family = None
    if body.family_snapshot_id:
        snapshot = await owned(db, EngineEvent, body.family_snapshot_id, user_id)
        if snapshot.kind != "winner_families":
            raise AppError("FAMILY_NOT_FOUND", "Choose a winner-family snapshot", 404)
        if snapshot.subject_id != account.id:
            raise AppError(
                "FAMILY_ACCOUNT_MISMATCH", "Refresh families for the connected account", 409
            )
        families = snapshot.data["result"]["classification"]["families"]
        if body.family_index is None or body.family_index >= len(families):
            raise AppError("FAMILY_NOT_FOUND", "Choose an existing family index", 404)
        family = families[body.family_index]
        if source.id not in {member["reel_id"] for member in family["members"]}:
            raise AppError(
                "WINNER_FAMILY_MISMATCH", "The selected source must belong to this family", 409
            )
        frozen = next(
            item for item in snapshot.data["source"]["examples"] if item["reel_id"] == source.id
        )
        if frozen["source_text"] != source_text[:10000]:
            raise AppError(
                "FAMILY_SOURCE_CHANGED", "Refresh winner families after source text changes", 409
            )
    key = "reignite-plan:" + str(run_id)
    saved = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    context = {
        "source_text": source_text[:12000],
        "count": body.count,
        "target": body.target,
        "winner_family": family,
    }
    if saved:
        plan = ReignitePlan.model_validate(saved.data, context={"source": context})
    else:
        generated = await generator.llm.generate("reignite", context, ReignitePlan)
        plan = ReignitePlan.model_validate(generated.model_dump(), context={"source": context})
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key=key,
                kind="reignite_plan",
                subject_id=source.id,
                data=plan.model_dump(),
            )
        )
        await db.commit()
    evidence = [
        {
            "id": source.id,
            "caption": source.data.get("caption", ""),
            "transcript": source.data.get("transcript"),
            "metrics": {
                key: source.data.get(key)
                for key in ["play_count", "view_count", "likes_count", "comments_count"]
            },
            "qualification": "observed_sample_not_proven_pattern",
        }
    ]
    cards = []
    exclude = [
        {
            "title": source.data.get("title", ""),
            "angle": source.data.get("caption", ""),
            "hook": source_text[:220],
        }
    ]
    for index, variation in enumerate(plan.variations):
        state = await db.scalar(
            select(IdeaState).where(
                IdeaState.user_id == user_id,
                IdeaState.metadata_json["reignite_run"].as_string() == str(run_id),
                IdeaState.metadata_json["variation_index"].as_integer() == index,
            )
        )
        if state:
            idea = await db.get(ContentIdea, state.idea_id)
        else:
            data = await generator.generate(
                "own",
                "reel",
                objective=body.objective,
                frozen_evidence=evidence,
                concept={"title": variation.title, "angle": variation.angle},
                exclude=exclude,
                instruction=f"Reignite core concept: {plan.core_concept}. Source anchor: {plan.source_quote}. Treatment: {variation.model_dump()}. Preserve the concept; produce a genuinely different execution. Not a Daily3 card.",
            )
            idea = await generator.save(
                data,
                metadata={
                    "artifact_type": "reignite",
                    "reignite_run": str(run_id),
                    "variation_index": index,
                    "winner_reel_id": source.id,
                    "family_snapshot_id": body.family_snapshot_id,
                    "family_index": body.family_index,
                    "core_concept": plan.core_concept,
                    "variation_extras": variation.model_dump(),
                    "target": body.target,
                    "trial_api_verified": False,
                    "calibrated_performance_score": None,
                },
            )
            await db.commit()
        exclude.append(idea.data)
        cards.append({"idea_id": idea.id, "content": idea.data, "extras": variation.model_dump()})
    return {
        "winner_id": source.id,
        "core_concept": plan.core_concept,
        "cards": cards,
        "daily3_slot_filled": False,
        "target": body.target,
        "trial_publishing": "manual_export_only" if body.target == "trial_manual" else None,
        "trial_capabilities": await trial_capabilities(db, user_id)
        if body.target == "trial_manual"
        else None,
        "calibrated_performance_score": None,
        "confidence": "unqualified_observed_source",
        "limitations": plan.limitations
        + [
            "Variations are creative hypotheses; current counters do not establish a proven personal pattern."
        ],
    }
