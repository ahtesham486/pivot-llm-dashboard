"""Source-grounded sample distributions, never invented niche probabilities."""

from collections import Counter
from copy import deepcopy

from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import EngineEvent
from app.models.entities import InstagramAccount, now, uid
from app.schemas.niches import NicheLabel, NicheLabels
from app.services.engine_policy import fingerprint
from app.services.generation import GenerationService


async def latest_mix(db, user_id):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    row = await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "niche_mix",
            EngineEvent.data["account_id"].as_string() == (account.id if account else ""),
            EngineEvent.data["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
        )
        .order_by(EngineEvent.created_at.desc())
        .limit(1)
    )
    return await apply_overrides(db, user_id, row.data, account) if row else None


async def apply_overrides(db, user_id, data, account):
    override = await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "niche_label_correction",
            EngineEvent.data["account_id"].as_string() == (account.id if account else ""),
            EngineEvent.data["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
        )
        .order_by(EngineEvent.created_at.desc(), EngineEvent.id.desc())
        .limit(1)
    )
    if not override or not override.data["changes"]:
        return data
    output = deepcopy(data)
    changed = {}
    for label in output["assignments"]:
        if label["source_id"] in override.data["changes"]:
            label["category"] = override.data["changes"][label["source_id"]]
            label["model_confidence"] = "unknown"
            if label["category"] == "unclassified":
                label["support_quote"] = None
            changed[label["source_id"]] = label["category"]
    output["distribution"] = distribution(
        [NicheLabel.model_validate(row) for row in output["assignments"]]
    )
    output["creator_confirmed_categories"] = changed
    output["model_source_fingerprint"] = data["source_fingerprint"]
    output["source_fingerprint"] = fingerprint([data["source_fingerprint"], changed])
    return output


async def correct_mix(db, user_id, body):
    from app.services.identity import account as current_account
    from app.services.identity import latest, record

    linked = await current_account(db, user_id)
    current = await latest_mix(db, user_id)
    if not current or current["source_fingerprint"] != body.expected_source_fingerprint:
        raise AppError(
            "NICHE_SNAPSHOT_CONFLICT",
            "Refresh the current owned niche profile before correcting it",
            409,
        )
    ids = {row["source_id"] for row in current["assignments"]}
    if set(body.changes) - ids:
        raise AppError(
            "NICHE_SOURCE_NOT_FOUND",
            "Correct only sources present in the current owned sample",
            404,
        )
    previous = await latest(db, user_id, "niche_label_correction", linked)
    changes = dict(previous.data["changes"]) if previous else {}
    for key, value in body.changes.items():
        if value is None:
            changes.pop(key, None)
        else:
            changes[key] = " ".join(value.casefold().split())
    await record(
        db,
        user_id,
        "niche_label_correction",
        {
            "changes": changes,
            "source_ids": sorted(changes),
            "provenance": "explicit_creator_confirmation",
            "performance_claim": False,
        },
    )
    return await latest_mix(db, user_id)


def distribution(labels):
    counts = Counter(row.category for row in labels)
    total = len(labels)
    # Largest remainder rounds to exactly 100.00%, including unclassified posts.
    units = {key: value * 10000 // total for key, value in counts.items()}
    order = sorted(counts, key=lambda key: (-(counts[key] * 10000 % total), key))
    for key in order[: 10000 - sum(units.values())]:
        units[key] += 1
    return [
        {"category": key, "posts": counts[key], "share_percent": units[key] / 100}
        for key in sorted(counts, key=lambda key: (-counts[key], key))
    ]


async def refresh_mix(db, user_id, run_id=None):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    generator = GenerationService(db, user_id, run_id)
    evidence = await generator.evidence("own")
    posts = []
    sampled = [
        item
        for item in evidence
        if item.get("qualification") != "creator_supplied_identity_context"
        and not item.get("pattern_guard")
    ][:50]
    for item in sampled:
        text = "\n".join(value for value in [item.get("caption"), item.get("transcript")] if value)
        posts.append({"id": item["id"], "text": text[:3500], "excerpted": len(text) > 3500})
    if not posts:
        raise AppError(
            "OWN_CONTENT_REQUIRED", "Scan your Instagram content before inferring a niche mix", 409
        )
    snapshot_key = "niche-mix:" + fingerprint(
        [account.id if account else None, account.ig_user_id if account else None, posts]
    )
    prior = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id, EngineEvent.event_key == snapshot_key
        )
    )
    if prior:
        return await apply_overrides(db, user_id, prior.data, account)
    result = await generator.llm.generate("niche_mix", {"posts": posts}, NicheLabels)
    # Revalidate even adapters/fakes before persisting a distribution.
    result = NicheLabels.model_validate(result.model_dump(), context={"source": {"posts": posts}})
    data = {
        **(
            {"account_id": account.id, "provider_user_id": account.ig_user_id}
            if (
                account := await db.scalar(
                    select(InstagramAccount).where(InstagramAccount.user_id == user_id)
                )
            )
            else {}
        ),
        "id": uid(),
        "captured_at": now().isoformat(),
        "sample_count": len(posts),
        "distribution": distribution(result.labels),
        "assignments": result.model_dump()["labels"],
        "source_fingerprint": fingerprint(posts),
        "basis": "one_primary_category_per_sampled_post",
        "scope": "sampled_own_caption_and_transcript_text",
        "confidence_calibrated": False,
        "visual_identity_verified": False,
        "unclassified_in_denominator": True,
        "limitations": [
            "Sample shares are not audience composition or performance scores.",
            "Only sampled caption/transcript text is classified; visuals are not inspected.",
            "Confidence labels are model self-assessments, not calibrated probabilities.",
        ],
    }
    db.add(
        EngineEvent(
            user_id=user_id, event_key=snapshot_key, kind="niche_mix", subject_id=user_id, data=data
        )
    )
    await db.flush()
    return await apply_overrides(db, user_id, data, account)
