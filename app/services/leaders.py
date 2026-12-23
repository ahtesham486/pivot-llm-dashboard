"""Admin-screened leader catalogue; selection never invents public accounts."""

from datetime import datetime
from typing import Literal

from pydantic import Field, HttpUrl, field_validator, model_validator
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent
from app.models.entities import Influencer, InstagramAccount, now
from app.schemas.inputs import Input
from app.services.engine_policy import aware
from app.services.entitlements import configuration


class CuratedLeader(Input):
    username: str = Field(pattern=r"^[A-Za-z0-9_.]{1,30}$")
    content_areas: list[str] = Field(min_length=1, max_length=10)
    tier: Literal["mega", "macro", "mid", "micro"]
    country: str = Field(default="", max_length=100)
    language: str = Field(default="", max_length=100)
    source_url: HttpUrl
    reviewed_at: datetime
    expires_at: datetime
    screening_notes: str = Field(min_length=1, max_length=3000)
    active: bool = True

    @field_validator("source_url")
    @classmethod
    def instagram_source(cls, value):
        if value.host not in {"instagram.com", "www.instagram.com"}:
            raise ValueError("Leader evidence must reference an Instagram profile")
        return value

    @model_validator(mode="after")
    def dates(self):
        if self.reviewed_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("Review dates need timezone offsets")
        if self.reviewed_at > now() or self.expires_at <= self.reviewed_at:
            raise ValueError("Review must be recorded already and expire after review")
        return self


class LeaderCatalogue(Input):
    leaders: list[CuratedLeader] = Field(max_length=5000)

    @model_validator(mode="after")
    def duplicates(self):
        names = [r.username.lower() for r in self.leaders]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate leader handles are not allowed")
        return self


TIERS = ("micro", "mid", "macro", "mega")


def tier_distance(preferred, actual):
    if preferred not in TIERS or actual not in TIERS:
        return None
    return abs(TIERS.index(preferred) - TIERS.index(actual))


def rank_screened_leaders(candidates, profile, own_username=None, instant=None):
    """Ordinal niche/tier fit, not a calibrated performance or relevance probability."""
    instant = instant or now()
    areas = {value.strip().casefold() for value in profile.get("content_areas", [])}
    preferred = profile.get("leader_tier")
    ranked = []
    for row in candidates:
        overlap = areas & {value.strip().casefold() for value in row.content_areas}
        if not row.active or not overlap or aware(row.expires_at) <= instant:
            continue
        if own_username and row.username.casefold() == own_username.casefold():
            continue
        distance = tier_distance(preferred, row.tier)
        locale_matches = int(
            bool(row.country) and row.country.casefold() == profile.get("country", "").casefold()
        ) + int(
            bool(row.language) and row.language.casefold() == profile.get("language", "").casefold()
        )
        # Within screened niche matches, prefer a known creator tier before distant tiers.
        key = (
            distance if distance is not None else 0,
            -sum(profile.get("niche_weights", {}).get(niche, 0) for niche in overlap),
            -len(overlap),
            -locale_matches,
            row.username.casefold(),
        )
        details = {
            "matched_niches": sorted(overlap),
            "creator_tier": preferred,
            "creator_tier_provenance": "creator_supplied" if preferred else "unknown",
            "leader_tier": row.tier,
            "tier_distance": distance,
            "locale_matches": locale_matches,
            "ranking_policy": "screened_niche_then_tier_distance_v1",
            "calibrated_score": None,
            "matched_sample_share": sum(
                profile.get("niche_weights", {}).get(niche, 0) for niche in overlap
            )
            if profile.get("niche_weights")
            else None,
        }
        ranked.append((key, row, details))
    return sorted(ranked, key=lambda item: item[0])


async def assign_curated_leaders(db, user_id):
    # Preserve existing manually selected accounts. Rotation needs an explicit policy.
    existing = (await db.scalars(selected_leaders(user_id))).all()
    if existing:
        return {"selected": len(existing), "source": "existing_selection"}
    catalogue = await configuration(db, "leader_catalogue")
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not catalogue or not profile:
        return {"selected": 0, "status": "curated_catalogue_or_creator_profile_missing"}
    try:
        candidates = LeaderCatalogue.model_validate(catalogue.data).leaders
    except ValueError as exc:
        raise AppError(
            "CATALOGUE_INVALID", "Curated leader catalogue needs administrator review", 409
        ) from exc
    from app.services.identity import leader_profile

    effective = await leader_profile(db, user_id) if account else profile.data
    ranked = rank_screened_leaders(candidates, effective, account.username if account else None)
    selected = ranked[:3]
    if effective.get("leader_tier") not in TIERS:
        varied: list[tuple] = []
        for entry in ranked:
            if entry[1].tier not in {item[1].tier for item in varied}:
                varied.append(entry)
            if len(varied) == 3:
                break
        selected = (varied + [entry for entry in ranked if entry not in varied])[:3]
    for _, row, fit in selected:
        record = await db.scalar(
            select(Influencer).where(
                Influencer.user_id == user_id, Influencer.username == row.username.lower()
            )
        )
        if record is not None:
            record.profile = {
                **record.profile,
                "_pivot_active": True,
                "curation": {
                    "version": catalogue.version,
                    "tier": row.tier,
                    "fit": fit,
                    "source_url": str(row.source_url),
                    "reviewed_at": row.reviewed_at.isoformat(),
                },
            }
        else:
            db.add(
                Influencer(
                    user_id=user_id,
                    username=row.username.lower(),
                    profile={
                        "curation": {
                            "version": catalogue.version,
                            "tier": row.tier,
                            "fit": fit,
                            "source_url": str(row.source_url),
                            "reviewed_at": row.reviewed_at.isoformat(),
                        }
                    },
                )
            )
    if selected:
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key=f"curated-leaders:{catalogue.id}",
                kind="leaders_assigned",
                subject_id=catalogue.id,
                data={"count": len(selected), "catalogue_version": catalogue.version},
            )
        )
        await db.commit()
    return {
        "selected": len(selected),
        "status": "selected" if selected else "no_screened_niche_match",
        "catalogue_version": catalogue.version,
    }


def selected_leaders(user_id):
    return select(Influencer).where(
        Influencer.user_id == user_id,
        Influencer.profile["_pivot_active"].as_boolean().is_not(False),
    )


async def select_leader_handles(db, user_id, usernames, scraper, run_id):
    """Verify replacements before switching selection; preserve all prior history."""
    from app.models.entities import User

    prior_event = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id,
            EngineEvent.event_key == f"leader-selection:{run_id}",
        )
    )
    if prior_event:
        return prior_event.data
    profiles = {}
    for username in usernames:
        profiles[username] = (await scraper.get_profile(username)).model_dump(mode="json")
    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    records = (await db.scalars(select(Influencer).where(Influencer.user_id == user_id))).all()
    by_handle = {row.username: row for row in records}
    for row in records:
        row.profile = {**row.profile, "_pivot_active": row.username in usernames}
    for username, profile in profiles.items():
        if username in by_handle:
            by_handle[username].profile = {
                **by_handle[username].profile,
                **profile,
                "_pivot_active": True,
            }
        else:
            db.add(
                Influencer(
                    user_id=user_id, username=username, profile={**profile, "_pivot_active": True}
                )
            )
    result = {
        "selected": usernames,
        "history_preserved": True,
        "source": "explicit_creator_selection",
    }
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key=f"leader-selection:{run_id}",
            kind="leader_selection_changed",
            subject_id=run_id,
            data=result,
        )
    )
    await db.commit()
    return result
