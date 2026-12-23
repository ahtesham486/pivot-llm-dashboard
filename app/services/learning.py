"""Qualified observed patterns, never model-assigned performance proof."""

import hashlib
import re
from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import func, select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import EngineEvent, Outcome, Publication, SourceEvidence
from app.models.entities import InstagramAccount, LLMCall, Reel, now, uid
from app.schemas.learning import (
    EvidenceClass,
    LearningPolicy,
    LearningState,
    Mode,
    PatternInput,
    PatternSemantics,
    PatternView,
    Qualification,
)
from app.services.engine_policy import aware, fingerprint
from app.services.entitlements import configuration
from app.services.llm import PROMPTS, LLMClient
from app.services.performance import (
    median,
    observed_value,
    percentile,
    permitted_cohort,
    policy_record,
)


def prompt_version():
    return (
        "sha256:"
        + hashlib.sha256(
            (PROMPTS / "system.v1.md").read_bytes()
            + (PROMPTS / "pattern_membership.v1.md").read_bytes()
        ).hexdigest()[:24]
    )


async def learning_policy(db):
    row = await configuration(db, "learning_policy")
    if not row:
        return None, None
    try:
        policy = LearningPolicy.model_validate(row.data)
    except ValueError:
        return row, None
    if aware(policy.expires_at) <= now() or policy.classifier_prompt_version != prompt_version():
        return row, None
    return row, policy


async def source_records(db, user_id, account, ids):
    pubs = (
        await db.scalars(
            select(Publication).where(
                Publication.user_id == user_id,
                Publication.id.in_(ids),
                Publication.data["account_id"].as_string() == account.id,
                Publication.data["provider_user_id"].as_string() == account.ig_user_id,
            )
        )
    ).all()
    evidence = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id,
                SourceEvidence.lane == "own",
                SourceEvidence.external_id.in_([row.platform_post_id for row in pubs]),
            )
        )
    ).all()
    by_external = {row.external_id: row for row in evidence}
    codes = {(row.data.get("source_url") or "").rstrip("/").split("/")[-1] for row in evidence}
    reels = (
        await db.scalars(
            select(Reel).where(
                Reel.user_id == user_id, Reel.owner_type == "self", Reel.shortcode.in_(codes)
            )
        )
    ).all()
    by_code = {row.shortcode: row for row in reels}
    outcomes = (
        await db.scalars(
            select(Outcome).where(
                Outcome.user_id == user_id,
                Outcome.publication_id.in_(ids),
                Outcome.checkpoint == "d7",
            )
        )
    ).all()
    by_post = {row.publication_id: row for row in outcomes}
    result = {}
    for pub in pubs:
        source = by_external.get(pub.platform_post_id)
        if (
            not source
            or not source.eligible
            or source.data.get("availability") == "removed"
            or (source.expires_at and aware(source.expires_at) <= now())
        ):
            continue
        code = (source.data.get("source_url") or "").rstrip("/").split("/")[-1]
        reel = by_code.get(code)
        text = "\n".join(
            str(value)
            for value in [
                source.data.get("caption"),
                source.data.get("transcript") or (reel.data.get("transcript") if reel else None),
            ]
            if value
        )[:16000]
        if pub.verified and pub.data.get("availability") != "removed" and text:
            result[pub.id] = {
                "legacy_reel_id": reel.id if reel else None,
                "pub": pub,
                "outcome": by_post.get(pub.id),
                "source": source,
                "text": text,
            }
    return result


async def definitions(db, user_id, account_id, provider_id):
    root = func.coalesce(EngineEvent.data["root_pattern_id"].as_string(), EngineEvent.id)
    ranked = (
        select(
            EngineEvent.id.label("id"),
            func.row_number()
            .over(
                partition_by=root, order_by=(EngineEvent.created_at.desc(), EngineEvent.id.desc())
            )
            .label("position"),
        )
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "pattern_definition",
            EngineEvent.subject_id == account_id,
            EngineEvent.data["provider_user_id"].as_string() == provider_id,
        )
        .subquery()
    )
    rows = (
        await db.scalars(
            select(EngineEvent)
            .join(ranked, EngineEvent.id == ranked.c.id)
            .where(ranked.c.position == 1)
            .order_by(EngineEvent.created_at.desc(), EngineEvent.id.desc())
        )
    ).all()
    latest: dict[str, EngineEvent] = {}
    for row in rows:
        latest.setdefault(row.data.get("root_pattern_id") or row.id, row)
    return list(latest.values())


async def register_pattern(db, user_id, body: PatternInput, parent_id=None):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account:
        raise AppError("IG_DISCONNECTED", "Connect Instagram before registering a pattern", 409)
    current = await definitions(db, user_id, account.id, account.ig_user_id)
    parent = await owned(db, EngineEvent, parent_id, user_id) if parent_id else None
    if parent and (
        parent.kind != "pattern_definition"
        or parent.subject_id != account.id
        or parent.data.get("provider_user_id") != account.ig_user_id
    ):
        raise AppError("PATTERN_NOT_FOUND", "Select a pattern for this account", 404)
    if parent and not any(row.id == parent.id for row in current):
        raise AppError("PATTERN_VERSION_CONFLICT", "Revise the current pattern definition", 409)
    if not parent and len(current) >= 100:
        raise AppError(
            "PATTERN_REGISTRY_LIMIT",
            "Revise existing hypotheses; at most 100 pattern families are supported",
            422,
        )
    sources = await source_records(
        db, user_id, account, [row.publication_id for row in body.members]
    )
    for member in body.members:
        source = sources.get(member.publication_id)
        if (
            not source
            or source["pub"].data.get("format") != body.format
            or member.quote not in source["text"]
        ):
            raise AppError(
                "PATTERN_SOURCE_INVALID",
                "Select owned, active, same-format posts with exact source quotes",
                422,
            )
    identity = fingerprint(
        [body.label.casefold().strip(), body.feature, body.format, body.metric, body.denominator]
    )
    if not parent and any(row.data.get("identity") == identity for row in current):
        raise AppError(
            "PATTERN_ALREADY_REGISTERED",
            "Revise the existing pattern instead of duplicating it",
            409,
        )
    row = EngineEvent(
        id=uid(),
        user_id=user_id,
        event_key=f"pattern-definition:{uid()}",
        kind="pattern_definition",
        subject_id=account.id,
        data={
            "definition": body.model_dump(),
            "provider_user_id": account.ig_user_id,
            "identity": identity,
            "root_pattern_id": (parent.data.get("root_pattern_id") or parent.id)
            if parent
            else None,
            "parent_id": parent_id,
        },
    )
    db.add(row)
    await db.flush()
    return {"pattern_id": row.id, "status": "registered_unproven"}


async def set_lifecycle(db, user_id, pattern_id, body):
    row = await owned(db, EngineEvent, pattern_id, user_id)
    if row.kind != "pattern_definition":
        raise AppError("PATTERN_NOT_FOUND", "Pattern not found", 404)
    root = row.data.get("root_pattern_id") or row.id
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key=f"pattern-lifecycle:{uid()}",
            kind="pattern_lifecycle",
            subject_id=root,
            data=body.model_dump(),
        )
    )
    return {"pattern_id": pattern_id, "active": body.active}


def independent_examples(samples, threshold):
    ordered = sorted(samples, key=lambda row: (row["published_at"], row["id"]))
    parents = list(range(len(ordered)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    shingles = []
    for sample in ordered:
        words = re.findall(r"\w+", sample["text"].casefold())
        shingles.append(set(zip(words, words[1:], words[2:])) or {tuple(words)})
    for i, sample in enumerate(ordered):
        for j in range(i):
            similarity = len(shingles[i] & shingles[j]) / max(1, len(shingles[i] | shingles[j]))
            if sample["cluster"] == ordered[j]["cluster"] or similarity >= threshold:
                parents[root(i)] = root(j)
    groups: dict[int, dict] = {}
    for index, sample in enumerate(ordered):
        groups.setdefault(root(index), sample)
    return list(groups.values())


def qualify(
    samples, policy, peer_median, upper_bound
) -> tuple[Qualification, list[dict], list[str]]:
    distinct = independent_examples(samples, policy.repeat_similarity_threshold)
    positive, negative = [], []
    for row in distinct:
        if row["value"] > peer_median:
            # A breakout/outlier needs a later independent, non-outlier positive follow-up.
            if row["value"] <= upper_bound or any(
                other["published_at"] > row["published_at"]
                and peer_median < other["value"] <= upper_bound
                for other in distinct
            ):
                positive.append(row)
        if row["percentile"] <= policy.negative_max_percentile:
            negative.append(row)
    if len(positive) >= policy.minimum_positive_clusters:
        return "qualified_positive", positive, []
    if len(negative) >= policy.minimum_negative_clusters and not any(
        row["value"] > peer_median for row in distinct
    ):
        return "qualified_negative", negative, []
    return (
        "unproven",
        distinct,
        ["insufficient_independent_consistent_peer_qualified_examples_or_breakout_followup"],
    )


def next_mode(previous, count, policy) -> Mode:
    if count == 0:
        return "peer_led"
    if previous == "own_led" and count >= policy.own_exit:
        return "own_led"
    if count >= policy.own_enter:
        return "own_led"
    if previous in {"own_led", "blended"} and count >= policy.blended_exit:
        return "blended"
    return "blended" if count >= policy.blended_enter else "peer_led"


async def learning_state(db, user_id, *, run_id=None, allow_model=False, persist=False):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    empty = LearningState(
        account_id=account.id if account else None,
        provider_user_id=account.ig_user_id if account else None,
        mode="peer_led",
        proposed_mode="peer_led",
        transition_confirmations=0,
        positive_patterns=0,
        prior_weight=0,
        patterns=[],
        exclusions=[],
    )
    if not account:
        empty.exclusions = ["connected_account_unavailable"]
        return empty
    learning_record, policy = await learning_policy(db)
    performance_record, performance = await policy_record(db)
    rows = await definitions(db, user_id, account.id, account.ig_user_id)
    sources = (
        await source_records(
            db,
            user_id,
            account,
            list(
                {
                    item["publication_id"]
                    for row in rows
                    for item in row.data["definition"]["members"]
                }
            ),
        )
        if rows
        else {}
    )
    cohorts = {}
    reliabilities = {}
    score_rows = (
        (
            await db.scalars(
                select(EngineEvent)
                .where(
                    EngineEvent.user_id == user_id,
                    EngineEvent.kind == "objective_success_score",
                    EngineEvent.subject_id.in_(list(sources)),
                )
                .order_by(EngineEvent.created_at.desc())
                .limit(500)
            )
        ).all()
        if sources
        else []
    )
    for row in rows:
        definition = PatternInput.model_validate(row.data["definition"])
        root = row.data.get("root_pattern_id") or row.id
        lifecycle = await db.scalar(
            select(EngineEvent)
            .where(
                EngineEvent.user_id == user_id,
                EngineEvent.kind == "pattern_lifecycle",
                EngineEvent.subject_id == root,
            )
            .order_by(EngineEvent.created_at.desc(), EngineEvent.id.desc())
            .limit(1)
        )
        exclusions = []
        valid = []
        for member in definition.members:
            source = sources.get(member.publication_id)
            if (
                source
                and source["pub"].data.get("format") == definition.format
                and member.quote in source["text"]
            ):
                position = source["text"].index(member.quote)
                excerpt = source["text"][
                    max(0, position - 500) : position + len(member.quote) + 500
                ]
                valid.append(
                    {
                        "publication_id": member.publication_id,
                        "text": excerpt,
                        "full_text_hash": fingerprint(source["text"]),
                    }
                )
        source_hash = fingerprint([row.id, valid])
        semantics = None
        cohort = None
        if lifecycle and not lifecycle.data["active"]:
            exclusions.append("pattern_invalidated_by_creator")
        elif not valid:
            exclusions.append("source_removed_changed_expired_or_wrong_account")
        elif not policy or not performance:
            exclusions.append("approved_learning_classifier_or_performance_policy_unavailable")
        else:
            if len(valid) != len(definition.members):
                exclusions.append("some_sources_unavailable_or_quote_changed")
            caches = (
                await db.scalars(
                    select(EngineEvent)
                    .where(
                        EngineEvent.user_id == user_id,
                        EngineEvent.kind == "pattern_semantics",
                        EngineEvent.subject_id == row.id,
                        EngineEvent.data["source_hash"].as_string() == source_hash,
                    )
                    .order_by(EngineEvent.created_at.desc())
                    .limit(20)
                )
            ).all()
            semantics = next(
                (
                    cache.data["classification"]
                    for cache in caches
                    if cache.data.get("model") in policy.classifier_models
                    and cache.data.get("prompt_version") == prompt_version()
                ),
                None,
            )
            attempted = (
                await db.scalar(
                    select(EngineEvent).where(
                        EngineEvent.user_id == user_id,
                        EngineEvent.event_key == f"pattern-semantics:{run_id}:{row.id}",
                    )
                )
                if allow_model
                else None
            )
            if attempted and attempted.data["source_hash"] != source_hash:
                raise AppError(
                    "PATTERN_SOURCE_CHANGED",
                    "Source changed during a resumed refresh; start a new job",
                    409,
                )
            if semantics is None and allow_model and not attempted:
                if not run_id:
                    raise AppError(
                        "PATTERN_JOB_REQUIRED", "Semantic refresh requires a durable job", 409
                    )
                result = await LLMClient(db, user_id, run_id).generate(
                    "pattern_membership",
                    {"pattern": definition.model_dump(exclude={"members"}), "examples": valid},
                    PatternSemantics,
                )
                trace = await db.scalar(
                    select(LLMCall)
                    .where(
                        LLMCall.user_id == user_id,
                        LLMCall.run_id == run_id,
                        LLMCall.task == "pattern_membership",
                        LLMCall.success.is_(True),
                    )
                    .order_by(LLMCall.created_at.desc())
                    .limit(1)
                )
                model = (trace.usage.get("provider_model") or trace.model) if trace else None
                actual_prompt = trace.prompt_version if trace else None
                db.add(
                    EngineEvent(
                        user_id=user_id,
                        event_key=f"pattern-semantics:{run_id}:{row.id}",
                        kind="pattern_semantics",
                        subject_id=row.id,
                        data={
                            "source_hash": source_hash,
                            "classification": result.model_dump(),
                            "model": model,
                            "prompt_version": actual_prompt,
                        },
                    )
                )
                await db.flush()
                semantics = (
                    result.model_dump()
                    if model in policy.classifier_models and actual_prompt == prompt_version()
                    else None
                )
            if semantics is None:
                exclusions.append("validated_semantic_membership_unavailable")
        samples = []
        qualification: Qualification = "unproven"
        support: list[dict] = []
        if semantics is not None:
            scope = (definition.format, definition.metric, definition.denominator)
            if scope not in cohorts:
                cohorts[scope] = await permitted_cohort(db, *scope, performance_record.version)
            cohort = cohorts[scope]
            if not cohort:
                exclusions.append("permitted_same_format_metric_denominator_d7_cohort_unavailable")
            else:
                for match in PatternSemantics.model_validate(
                    semantics, context={"source": {"examples": valid}}
                ).members:
                    source = sources[match.publication_id]
                    pub, outcome = source["pub"], source["outcome"]
                    if outcome and outcome.data.get("pattern_content_fingerprint") != fingerprint(
                        source["text"]
                    ):
                        exclusions.append("mature_content_provenance_missing_or_changed")
                        continue
                    if (
                        not match.supported
                        or not outcome
                        or aware(pub.published_at)
                        < now() - timedelta(days=policy.maximum_evidence_age_days)
                    ):
                        continue
                    _, _, value, reason = observed_value(
                        pub, outcome, definition.metric, definition.denominator, performance
                    )
                    if reason is None:
                        low, high = cohort.data["aggregate"]["winsor_bounds"]
                        samples.append(
                            {
                                "id": pub.id,
                                "source_id": source["source"].id,
                                "legacy_reel_id": source.get("legacy_reel_id"),
                                "quote": match.quote,
                                "outcome_id": outcome.id,
                                "text": source["text"],
                                "cluster": match.cluster,
                                "value": value,
                                "percentile": percentile(
                                    cohort.data["aggregate"]["values"], min(high, max(low, value))
                                ),
                                "published_at": aware(pub.published_at),
                                "observed_at": aware(outcome.observed_at),
                            }
                        )
                qualification, support, reasons = qualify(
                    samples,
                    policy,
                    cohort.data["aggregate"]["breakpoints"]["50"],
                    cohort.data["aggregate"]["winsor_bounds"][1],
                )
                exclusions += reasons
        if exclusions and any(
            value in exclusions
            for value in (
                "pattern_invalidated_by_creator",
                "source_removed_changed_expired_or_wrong_account",
            )
        ):
            qualification = "ineligible"
        cutoff = (
            min(
                aware(policy.expires_at),
                min(
                    (
                        sample["published_at"] + timedelta(days=policy.maximum_evidence_age_days)
                        for sample in support
                    ),
                    default=aware(policy.expires_at),
                ),
            )
            if policy
            else None
        )
        if cutoff and cohort and performance:
            cutoff = min(
                cutoff,
                aware(performance.expires_at),
                aware(datetime.fromisoformat(cohort.data["source"]["expires_at"])),
            )
        view = PatternView(
            account_id=account.id,
            provider_user_id=account.ig_user_id,
            pattern_id=row.id,
            label=definition.label,
            feature=definition.feature,
            format=definition.format,
            metric=definition.metric,
            denominator=definition.denominator,
            evidence_class=cast(
                EvidenceClass,
                {
                    "qualified_positive": "Eligible",
                    "qualified_negative": "Proven-negative",
                    "unproven": "Unproven",
                    "ineligible": "Ineligible",
                }[qualification],
            ),
            qualification=qualification,
            confidence="qualified_observational_not_causal"
            if qualification.startswith("qualified_")
            else "unproven",
            source_ids=[sample["id"] for sample in support],
            source_evidence_ids=sorted(
                {
                    value
                    for sample in support
                    for value in (sample["source_id"], sample.get("legacy_reel_id"))
                    if value
                }
            ),
            source_quotes=[sample["quote"] for sample in support],
            cohort_version=cohort.version if cohort else None,
            independent_clusters=len(support),
            observed_percentile=median(sample["percentile"] for sample in support)
            if support
            else None,
            last_observed_at=max(
                (sample["observed_at"].isoformat() for sample in support), default=None
            ),
            source_fingerprint=fingerprint(
                [
                    source_hash,
                    [(sample["id"], sample["outcome_id"], sample["value"]) for sample in support],
                    performance_record.version if performance_record else None,
                    learning_record.version if learning_record else None,
                    cohort.version if cohort else None,
                ]
            ),
            expires_at=cutoff.isoformat() if cutoff else None,
            exclusions=exclusions,
            performance_policy_version=performance_record.version if performance_record else None,
            learning_policy_version=learning_record.version if learning_record else None,
        )
        if view.qualification.startswith("qualified_"):
            from app.services.performance import reliability

            reliability_key = (view.format, view.metric)
            if reliability_key not in reliabilities:
                reliabilities[reliability_key] = (
                    await reliability(db, user_id, *reliability_key)
                ).model_dump(mode="json")
            view.collective_reliability = reliabilities[reliability_key]
            view.historical_objective_score_snapshot_ids = [
                score.id
                for score in score_rows
                if score.subject_id in view.source_ids
                and score.data.get("status") == "available"
                and score.data.get("policy_version") == view.performance_policy_version
            ]
        empty.patterns.append(view)
        if persist:
            key = "pattern-qualified:" + fingerprint(view.model_dump())
            if not await db.scalar(
                select(EngineEvent.id).where(
                    EngineEvent.user_id == user_id, EngineEvent.event_key == key
                )
            ):
                db.add(
                    EngineEvent(
                        user_id=user_id,
                        event_key=key,
                        kind="pattern_qualification",
                        subject_id=row.id,
                        data=view.model_dump(),
                    )
                )
    positive = [view for view in empty.patterns if view.qualification == "qualified_positive"]
    # Separate hypotheses on the same winning executions cannot inflate mode confidence.
    used: set[str] = set()
    for view in sorted(positive, key=lambda item: item.pattern_id):
        if not used.intersection(view.source_ids):
            empty.positive_patterns += 1
            used.update(view.source_ids)
    pointer = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id,
            EngineEvent.event_key == f"learning-mode:{account.id}:{account.ig_user_id}",
        )
    )
    previous = pointer.data if pointer else {}
    if not policy or not performance or empty.positive_patterns == 0:
        proposed = "peer_led"
    else:
        proposed = next_mode(previous.get("mode", "peer_led"), empty.positive_patterns, policy)
    from zoneinfo import ZoneInfo

    from app.models.engine import CreatorProfile

    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    local_day = str(now().astimezone(ZoneInfo(profile.timezone if profile else "UTC")).date())
    signature = fingerprint(
        [
            [
                (view.pattern_id, view.source_fingerprint, view.qualification)
                for view in empty.patterns
                if view.qualification == "qualified_positive"
            ],
            learning_record.version if learning_record else None,
            performance_record.version if performance_record else None,
            local_day,
        ]
    )
    current = previous.get("mode", "peer_led")
    if previous.get("policy_version") != (learning_record.version if learning_record else None):
        current = "peer_led"
    confirmations = previous.get("confirmations", 0) if previous.get("pending") == proposed else 0
    if previous.get("fingerprint") != signature:
        confirmations += 1
    if proposed == "peer_led" or (policy and confirmations >= policy.transition_observations):
        current = proposed
    if persist:
        data = {
            "mode": current,
            "pending": proposed,
            "confirmations": confirmations,
            "fingerprint": signature,
            "policy_version": learning_record.version if learning_record else None,
        }
        if pointer:
            if pointer.data.get("mode") != current:
                db.add(
                    EngineEvent(
                        user_id=user_id,
                        event_key=f"learning-transition:{uid()}",
                        kind="learning_mode_transition",
                        subject_id=account.id,
                        data={"from": pointer.data.get("mode"), "to": current, **data},
                    )
                )
            pointer.data = data
        else:
            db.add(
                EngineEvent(
                    user_id=user_id,
                    event_key=f"learning-mode:{account.id}:{account.ig_user_id}",
                    kind="learning_mode_state",
                    subject_id=account.id,
                    data=data,
                )
            )
        await db.flush()
    empty.mode, empty.proposed_mode, empty.transition_confirmations = (
        cast(Mode, current),
        cast(Mode, proposed),
        confirmations,
    )
    empty.prior_weight = {
        "peer_led": 0,
        "blended": policy.blended_prior_weight if policy else 0,
        "own_led": policy.own_prior_weight if policy else 0,
    }[current]
    if not policy or not performance:
        empty.exclusions = ["approved_learning_classifier_or_performance_policy_unavailable"]
    return empty


async def freeze_pattern_text(db, user_id, publication, native_post, captured_at):
    source = await db.scalar(
        select(SourceEvidence).where(
            SourceEvidence.user_id == user_id,
            SourceEvidence.lane == "own",
            SourceEvidence.external_id == publication.platform_post_id,
        )
    )
    if not source or not source.eligible:
        return None
    caption = native_post.get("caption")
    if isinstance(caption, str):
        source.data = {
            **source.data,
            "caption_reextract_required": source.data.get("caption_reextract_required", False)
            or source.data.get("caption", "") != caption,
            "caption": caption,
            "caption_fingerprint": fingerprint(caption),
            "caption_observed_at": captured_at.isoformat(),
        }
    elif source.data.get("caption"):
        return None  # Do not pretend an older caption was observed at the mature checkpoint.
    code = (source.data.get("source_url") or "").rstrip("/").split("/")[-1]
    reel = await db.scalar(
        select(Reel).where(
            Reel.user_id == user_id, Reel.owner_type == "self", Reel.shortcode == code
        )
    )
    text = "\n".join(
        str(value)
        for value in [
            source.data.get("caption"),
            source.data.get("transcript") or (reel.data.get("transcript") if reel else None),
        ]
        if value
    )[:16000]
    return fingerprint(text) if text else None


async def discover_patterns(db, user_id, run_id, body):
    from app.schemas.learning import PatternDiscovery

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account:
        raise AppError("IG_DISCONNECTED", "Connect Instagram first", 409)
    pubs = (
        await db.scalars(
            select(Publication.id)
            .where(
                Publication.user_id == user_id,
                Publication.data["account_id"].as_string() == account.id,
                Publication.data["provider_user_id"].as_string() == account.ig_user_id,
                Publication.data["format"].as_string() == body.format,
                Publication.verified.is_(True),
            )
            .order_by(Publication.published_at.desc())
            .limit(50)
        )
    ).all()
    sources = await source_records(db, user_id, account, pubs)
    examples = [{"publication_id": key, "text": source["text"]} for key, source in sources.items()]
    key = f"pattern-discovery:{run_id}"
    saved = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if not saved:
        proposals = (
            await LLMClient(db, user_id, run_id).generate(
                "pattern_discovery", {**body.model_dump(), "examples": examples}, PatternDiscovery
            )
            if examples
            else PatternDiscovery(patterns=[])
        )
        saved = EngineEvent(
            user_id=user_id,
            event_key=key,
            kind="pattern_discovery",
            subject_id=account.id,
            data={"patterns": proposals.model_dump()["patterns"]},
        )
        db.add(saved)
        await db.commit()
    for index, proposal in enumerate(saved.data["patterns"]):
        checkpoint = f"pattern-registered:{run_id}:{index}"
        if await db.scalar(
            select(EngineEvent.id).where(
                EngineEvent.user_id == user_id, EngineEvent.event_key == checkpoint
            )
        ):
            continue
        try:
            receipt = await register_pattern(db, user_id, PatternInput.model_validate(proposal))
        except AppError as error:
            if error.code != "PATTERN_ALREADY_REGISTERED":
                raise
            receipt = {"status": "already_registered"}
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key=checkpoint,
                kind="pattern_discovery_registered",
                subject_id=account.id,
                data=receipt,
            )
        )
        await db.commit()
    return (
        await learning_state(db, user_id, run_id=run_id, allow_model=True, persist=True)
    ).model_dump(mode="json")


async def validate_pattern_guards(db, user_id, guards):
    if not guards:
        return
    account = await db.scalar(
        select(InstagramAccount)
        .where(InstagramAccount.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    learning_row, learning = await learning_policy(db)
    performance_row, performance = await policy_record(db)
    if not learning or not performance:
        raise AppError(
            "PATTERN_EVIDENCE_INVALIDATED",
            "Pattern qualification policy expired or was revoked",
            409,
        )
    cohorts = {}
    for guard in guards:
        if (
            not account
            or guard.get("account_id") != account.id
            or guard.get("provider_user_id") != account.ig_user_id
        ):
            raise AppError(
                "PATTERN_EVIDENCE_INVALIDATED",
                "Pattern belongs to a different or disconnected account",
                409,
            )
        if (
            guard["learning_policy_version"] != learning_row.version
            or guard["performance_policy_version"] != performance_row.version
            or not guard.get("expires_at")
            or aware(datetime.fromisoformat(guard["expires_at"])) <= now()
        ):
            raise AppError(
                "PATTERN_EVIDENCE_INVALIDATED",
                "Pattern source qualification changed; refresh the brief",
                409,
            )
        scope = (guard["format"], guard["metric"], guard["denominator"])
        if scope not in cohorts:
            cohorts[scope] = await permitted_cohort(db, *scope, performance_row.version)
        cohort = cohorts[scope]
        if not cohort or cohort.version != guard["cohort_version"]:
            raise AppError(
                "PATTERN_EVIDENCE_INVALIDATED", "Pattern cohort changed or access was revoked", 409
            )


def pattern_evidence(state):
    chosen = []
    counts: dict[tuple[str, str], int] = {}
    for view in sorted(
        state.patterns,
        key=lambda item: (
            -(item.observed_percentile or 0)
            if item.qualification == "qualified_positive"
            else item.observed_percentile or 0,
            item.pattern_id,
        ),
    ):
        key = (view.format, view.qualification)
        if (
            view.qualification in {"qualified_positive", "qualified_negative"}
            and counts.get(key, 0) < 3
        ):
            chosen.append(view)
            counts[key] = counts.get(key, 0) + 1
    guard_fields = {
        "account_id",
        "provider_user_id",
        "pattern_id",
        "source_fingerprint",
        "qualification",
        "learning_policy_version",
        "performance_policy_version",
        "cohort_version",
        "expires_at",
        "format",
        "metric",
        "denominator",
    }
    return [
        {
            "id": "pattern:" + view.pattern_id,
            "caption": view.label + "\n" + "\n".join(view.source_quotes[:3]),
            "transcript": None,
            "metrics": {
                "observed_percentile": view.observed_percentile,
                "independent_clusters": view.independent_clusters,
            },
            "qualification": view.qualification,
            "evidence_class": view.evidence_class,
            "format": view.format,
            "observed_at": view.last_observed_at,
            "expires_at": view.expires_at,
            "pattern_guard": view.model_dump(mode="json", include=guard_fields),
            "performance_proven": True,
            "claim_scope": "observed_peer_qualified_pattern_not_causal_or_calibrated_prediction",
        }
        for view in chosen
    ]


def recommendation_context(state):
    return {
        "mode": state.mode,
        "proposed_mode": state.proposed_mode,
        "positive_patterns": state.positive_patterns,
        "prior_weight": state.prior_weight,
        "exclusions": state.exclusions,
        "patterns": [
            {
                key: value
                for key, value in item.items()
                if key in {"id", "caption", "qualification", "format", "metrics", "expires_at"}
            }
            for item in pattern_evidence(state)
        ],
    }


async def validate_current_pattern_guards(db, user_id, guards):
    if not guards:
        return
    current = {view.pattern_id: view for view in (await learning_state(db, user_id)).patterns}
    for guard in guards:
        view = current.get(guard["pattern_id"])
        if (
            not view
            or view.qualification != guard["qualification"]
            or view.source_fingerprint != guard["source_fingerprint"]
        ):
            raise AppError(
                "PATTERN_EVIDENCE_INVALIDATED",
                "Pattern was revised, invalidated, or lost current qualification",
                409,
            )
    await validate_pattern_guards(db, user_id, guards)
