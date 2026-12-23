"""Deterministic text matching. Similarity is not a calibrated probability."""

import re
from datetime import timedelta
from difflib import SequenceMatcher

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import EngineEvent, IdeaState, IdeaVersion, Publication
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, now, uid
from app.services.engine_policy import aware

THRESHOLDS = {"pending": 0.45, "inference": 0.75, "margin": 0.05}


def text_of(data):
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        return " ".join(text_of(v) for v in data)
    if isinstance(data, dict):
        return " ".join(
            text_of(v)
            for k, v in data.items()
            if k
            in {
                "hook",
                "script",
                "caption",
                "spoken_line",
                "spoken_text",
                "text",
                "line",
                "content",
                "beats",
                "voiceover",
            }
        )
    return ""


def similarity(left, right):
    def normalize(s):
        return " ".join(re.findall(r"\w+", s.casefold()))

    a, b = normalize(left), normalize(right)
    return SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


async def current_account(db, user_id):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account:
        raise AppError("IG_DISCONNECTED", "Connect Instagram first", 409)
    return account


async def intent(db, user_id, body):
    account = await current_account(db, user_id)
    version = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.user_id == user_id,
            IdeaVersion.idea_id == body.idea_id,
            IdeaVersion.number == body.version,
        )
    )
    if not version:
        raise AppError("VERSION_NOT_FOUND", "Select an owned saved version", 404)
    item = EngineEvent(
        user_id=user_id,
        event_key="match-intent:" + uid(),
        kind="publication_match_intent",
        subject_id=body.idea_id,
        data={
            "version": body.version,
            "account_id": account.id,
            "provider_user_id": account.ig_user_id,
            "expires_at": (now() + timedelta(days=7)).isoformat(),
            "publication_confirmed": False,
        },
    )
    db.add(item)
    await db.flush()
    return {"id": item.id, "idea_id": body.idea_id, **item.data}


async def match(db, user_id, publication_id, confirm=False):
    publication = await owned(db, Publication, publication_id, user_id)
    account = await current_account(db, user_id)
    if (
        not publication.verified
        or publication.data.get("account_id") != account.id
        or publication.data.get("provider_user_id") != account.ig_user_id
    ):
        raise AppError(
            "PUBLICATION_OWNERSHIP_UNVERIFIED", "Use a post verified for this account", 409
        )
    result = {
        "publication_id": publication.id,
        "status": "insufficient_evidence",
        "candidates": [],
        "selected": None,
        "thresholds": THRESHOLDS,
    }
    if publication.data.get("historical") or publication.data.get("availability") == "removed":
        result["status"] = "historical_or_removed_not_inferred"
        return result
    if publication.idea_id:
        result["status"] = "already_linked"
        result["selected"] = {"idea_id": publication.idea_id, "version": publication.version}
        return result
    native_text = publication.data.get("caption", "")
    from app.models.engine import IngestedPost

    post = await db.scalar(
        select(IngestedPost).where(
            IngestedPost.user_id == user_id,
            IngestedPost.account_id == account.id,
            IngestedPost.provider_user_id == account.ig_user_id,
            IngestedPost.media_id == publication.platform_post_id,
        )
    )
    if post:
        native_text = post.data.get("native", {}).get("caption", "")
    versions = (
        await db.execute(
            select(IdeaVersion, IdeaState, ContentIdea, AuditRun)
            .join(IdeaState, IdeaState.idea_id == IdeaVersion.idea_id)
            .join(ContentIdea, ContentIdea.id == IdeaVersion.idea_id)
            .join(AuditRun, AuditRun.id == ContentIdea.run_id)
            .where(
                IdeaVersion.user_id == user_id,
                IdeaState.user_id == user_id,
                ContentIdea.user_id == user_id,
                AuditRun.user_id == user_id,
                IdeaVersion.created_at <= publication.published_at,
                IdeaVersion.created_at >= aware(publication.published_at) - timedelta(days=7),
            )
        )
    ).all()
    groups: dict[str, dict] = {}
    used_ids = set(
        (
            await db.scalars(
                select(Publication.idea_id).where(
                    Publication.user_id == user_id,
                    Publication.idea_id.is_not(None),
                    Publication.id != publication.id,
                )
            )
        ).all()
    )
    for version, state, idea, run in versions:
        scope = (version.evidence_snapshot or {}).get("provider_user_id") or run.context.get(
            "foundation_snapshot", {}
        ).get("provider_user_id")
        if scope != account.ig_user_id or state.format != publication.data.get("format"):
            continue
        if idea.id in used_ids:
            continue
        candidate = {
            "idea_id": idea.id,
            "version": version.number,
            "score": similarity(native_text, text_of(version.data)),
            "algorithm": "normalized-text-sequence-v1",
            "calibrated_probability": False,
        }
        previous = groups.get(idea.id)
        if not previous or (candidate["score"], candidate["version"]) > (
            previous["score"],
            previous["version"],
        ):
            groups[idea.id] = candidate
    candidates = sorted(groups.values(), key=lambda c: (-c["score"], c["idea_id"]))
    result["candidates"] = candidates[:10]
    if not candidates:
        return result
    best = candidates[0]
    margin = best["score"] - (candidates[1]["score"] if len(candidates) > 1 else 0)
    intents = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id,
                EngineEvent.kind == "publication_match_intent",
                EngineEvent.subject_id == best["idea_id"],
            )
        )
    ).all()
    pending = next(
        (
            r
            for r in intents
            if r.data.get("provider_user_id") == account.ig_user_id
            and r.data.get("version") == best["version"]
            and aware(r.created_at) <= aware(publication.published_at)
            and aware(publication.published_at) <= aware(r.created_at) + timedelta(days=7)
            and aware(datetime_from(r.data["expires_at"])) > now()
        ),
        None,
    )
    auto_pending = False
    if pending and best["score"] >= THRESHOLDS["pending"]:
        eligible = (
            await db.scalars(
                select(Publication.id).where(
                    Publication.user_id == user_id,
                    Publication.verified.is_(True),
                    Publication.idea_id.is_(None),
                    Publication.data["account_id"].as_string() == account.id,
                    Publication.data["availability"].as_string() == "active",
                    Publication.data["historical"].as_boolean().is_(False),
                    Publication.data["provider_user_id"].as_string() == account.ig_user_id,
                    Publication.data["format"].as_string() == publication.data.get("format"),
                    Publication.published_at >= aware(pending.created_at),
                    Publication.published_at <= aware(pending.created_at) + timedelta(days=7),
                )
            )
        ).all()
        auto_pending = len(eligible) == 1 and eligible[0] == publication.id
    qualified = best["score"] >= THRESHOLDS["inference"] and margin >= THRESHOLDS["margin"]
    result["status"] = (
        "pending_auto_confirmed" if auto_pending else "proposed" if qualified else "ambiguous"
    )
    result["selected"] = best if auto_pending or qualified else None
    if auto_pending or qualified and confirm:
        from app.schemas.strategy import AttributionCorrection
        from app.services.outcomes import OutcomeService

        await OutcomeService(db, user_id).correct_attribution(
            publication.id,
            AttributionCorrection(confirmed=True, idea_id=best["idea_id"], version=best["version"]),
            method="pending_auto_confirmation" if auto_pending else "creator_confirmed_inference",
            creator_confirmed=not auto_pending,
        )
        result["status"] = "pending_auto_confirmed" if auto_pending else "confirmed"
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key="match:" + uid(),
                kind="publication_matched",
                subject_id=publication.id,
                data={
                    "selection": best,
                    "margin": margin,
                    "method": result["status"],
                    "thresholds": THRESHOLDS,
                    "provider_user_id": account.ig_user_id,
                },
            )
        )
    return result


def datetime_from(value):
    from datetime import datetime

    return datetime.fromisoformat(value)
