from sqlalchemy import func, select

from app.models.engine import EngineEvent, Outcome, Publication, SourceEvidence
from app.models.entities import Reel, now
from app.schemas.winner_families import FamilyClassification
from app.services.engine_policy import fingerprint
from app.services.generation import GenerationService
from app.services.measurements import comparable_metrics
from app.services.planner import PlannerService


async def classify_families(db, user_id, run_id, body):
    account = await PlannerService(db, user_id).account()
    observations = (
        await db.execute(
            select(Outcome, Publication)
            .join(Publication, Publication.id == Outcome.publication_id)
            .where(
                Outcome.user_id == user_id,
                Publication.user_id == user_id,
                Outcome.checkpoint == "d7",
                Publication.verified.is_(True),
                Publication.data["account_id"].as_string() == account.id,
                Publication.data["format"].as_string() == "reel",
                func.coalesce(Publication.data["availability"].as_string(), "active") != "removed",
            )
            .order_by(Outcome.observed_at.desc())
            .limit(500)
        )
    ).all()
    examples = []
    seen_texts = set()
    for outcome, publication in observations:
        if not outcome.data.get("mature") or not outcome.data.get("learning_eligible"):
            continue
        metrics = outcome.data.get("metrics", {})
        if body.metric not in comparable_metrics(
            publication.baseline, metrics, "d7", outcome.data.get("provenance")
        ):
            continue
        reference = publication.baseline.get("references", {}).get("d7", publication.baseline)
        median = reference["metrics"][body.metric]["median"]
        if metrics[body.metric] <= median:
            continue
        evidence = await db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id,
                SourceEvidence.lane == "own",
                SourceEvidence.external_id == publication.platform_post_id,
                SourceEvidence.eligible.is_(True),
            )
        )
        if not evidence:
            continue
        shortcode = (evidence.data.get("source_url") or "").rstrip("/").split("/")[-1]
        reel = await db.scalar(
            select(Reel).where(
                Reel.user_id == user_id, Reel.owner_type == "self", Reel.shortcode == shortcode
            )
        )
        if not reel:
            continue
        text = "\n".join(
            str(value) for value in [reel.data.get("caption"), reel.data.get("transcript")] if value
        )[:10000]
        key = fingerprint(" ".join(text.casefold().split()))
        if not text or key in seen_texts:
            continue
        seen_texts.add(key)
        examples.append(
            {
                "reel_id": reel.id,
                "publication_id": publication.id,
                "outcome_id": outcome.id,
                "source_text": text,
                "metric": body.metric,
                "value": metrics[body.metric],
                "reference_median": median,
                "observed_at": outcome.observed_at.isoformat(),
            }
        )
        if len(examples) == 50:
            break
    source = {
        "examples": examples,
        "account_id": account.id,
        "metric": body.metric,
        "classifier_version": 1,
    }
    key = "winner-families:" + fingerprint(source)
    prior = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if prior:
        return {"snapshot_id": prior.id, **prior.data["result"]}
    if len(examples) >= 2:
        classification = await GenerationService(db, user_id, run_id).llm.generate(
            "winner_families", source, FamilyClassification
        )
    else:
        classification = FamilyClassification(
            families=[],
            ungrouped_reel_ids=[row["reel_id"] for row in examples],
            limitations=[
                "At least two distinct text examples above an available frozen same-age personal reference are needed for grouping."
            ],
        )
    result = {
        "status": "classified" if len(examples) >= 2 else "insufficient_mature_examples",
        "metric": body.metric,
        "checkpoint": "d7",
        "observed_examples": len(examples),
        "classification": classification.model_dump(),
        "qualification": "descriptive_above_frozen_personal_reference_not_proven_pattern",
    }
    event = EngineEvent(
        user_id=user_id,
        event_key=key,
        kind="winner_families",
        subject_id=account.id,
        data={"result": result, "source": source, "captured_at": now().isoformat()},
    )
    db.add(event)
    await db.flush()
    return {"snapshot_id": event.id, **result}
