from datetime import timedelta
from statistics import median

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import EngineEvent, IssuedReport, Outcome, Publication
from app.models.entities import AuditRun, ContentIdea, Reel, now, uid
from app.services.engine_policy import aware, fingerprint
from app.services.versions import VersionService


class OutcomeService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    async def assert_content_scope(self, idea_id, provider_user_id):
        if not idea_id or not provider_user_id:
            return
        run = await self.db.scalar(
            select(AuditRun)
            .join(ContentIdea, ContentIdea.run_id == AuditRun.id)
            .where(
                ContentIdea.id == idea_id,
                ContentIdea.user_id == self.user_id,
                AuditRun.user_id == self.user_id,
            )
        )
        source_identity = (
            (run.context if run else {}).get("foundation_snapshot", {}).get("provider_user_id")
        )
        if source_identity and source_identity != provider_user_id:
            raise AppError(
                "ACCOUNT_CONTEXT_CHANGED",
                "A different account's package cannot be attributed as this account's recommendation",
                409,
            )

    async def register(self, body):
        if aware(body.published_at) > now():
            raise AppError("FUTURE_PUBLICATION", "A planned date is not a publication", 422)
        existing = await self.db.scalar(
            select(Publication).where(
                Publication.user_id == self.user_id,
                Publication.platform_post_id == body.platform_post_id,
            )
        )
        if existing:
            if body.idea_id and (
                existing.idea_id != body.idea_id
                or (body.version is not None and existing.version != body.version)
            ):
                raise AppError(
                    "ATTRIBUTION_CONFIRMATION_REQUIRED",
                    "This post is already recorded; explicitly confirm its attribution through the correction endpoint",
                    409,
                )
            return existing
        version = None
        origin = body.origin if body.origin == "creator_original" else "unknown"
        if body.idea_id:
            from app.models.engine import IdeaVersion

            _, state = await VersionService(self.db, self.user_id).state(body.idea_id)
            version = body.version or state.current_version
            if not await self.db.scalar(
                select(IdeaVersion.id).where(
                    IdeaVersion.idea_id == body.idea_id, IdeaVersion.number == version
                )
            ):
                raise AppError("VERSION_NOT_FOUND", "Published version does not exist", 404)
            selected_version = await self.db.scalar(
                select(IdeaVersion).where(
                    IdeaVersion.idea_id == body.idea_id, IdeaVersion.number == version
                )
            )
            initial_version = await self.db.scalar(
                select(IdeaVersion).where(
                    IdeaVersion.idea_id == body.idea_id, IdeaVersion.number == 1
                )
            )
            if selected_version is None or initial_version is None:
                raise AppError("VERSION_NOT_FOUND", "Publication lineage is incomplete", 409)
            if state.metadata_json.get("daily_date"):
                origin = (
                    "daily3_untouched"
                    if fingerprint(selected_version.data) == fingerprint(initial_version.data)
                    else "daily3_edited"
                )
            elif state.metadata_json.get("creator_original"):
                origin = "creator_refined"
            if aware(selected_version.created_at) > aware(body.published_at):
                origin = "unknown"
        from app.models.entities import InstagramAccount

        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        await self.assert_content_scope(body.idea_id, account.ig_user_id if account else None)
        historical = bool(account and aware(body.published_at) < aware(account.created_at))
        if historical:
            origin = "unknown"
        # Current baseline is frozen with provenance; it is not reconstructed D7 history.
        rows = (
            await self.db.scalars(
                select(Reel).where(Reel.user_id == self.user_id, Reel.owner_type == "self")
            )
        ).all()
        values = [
            r.data.get("play_count")
            if r.data.get("play_count") is not None
            else r.data.get("view_count")
            for r in rows
        ]
        values = [v for v in values if v is not None]
        baseline = {
            "median_views": median(values) if values else None,
            "sample_count": len(values),
            "captured_at": now().isoformat(),
            "kind": "current_sample",
            "maturity_known": False,
        }
        if account and body.idea_id:
            from app.services.baselines import freeze_reference

            baseline = await freeze_reference(
                self.db, self.user_id, account.id, body.published_at, state.format
            )
        row = Publication(
            user_id=self.user_id,
            platform_post_id=body.platform_post_id,
            idea_id=body.idea_id,
            version=version,
            origin=origin,
            verified=False,
            published_at=body.published_at,
            baseline=baseline,
            data={
                "match_method": "explicit_creator_selection",
                "verification": "creator_recorded",
                "historical": historical,
            },
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def correct_attribution(
        self, publication_id, body, *, method="explicit_creator_correction", creator_confirmed=True
    ):
        from app.models.engine import IdeaVersion

        publication = await owned(self.db, Publication, publication_id, self.user_id)
        await self.assert_content_scope(body.idea_id, publication.data.get("provider_user_id"))
        before = {
            "idea_id": publication.idea_id,
            "version": publication.version,
            "origin": publication.origin,
        }
        version, origin = None, body.origin
        if body.idea_id:
            _, state = await VersionService(self.db, self.user_id).state(body.idea_id)
            version = body.version
            selected = await self.db.scalar(
                select(IdeaVersion).where(
                    IdeaVersion.user_id == self.user_id,
                    IdeaVersion.idea_id == body.idea_id,
                    IdeaVersion.number == version,
                )
            )
            first = await self.db.scalar(
                select(IdeaVersion).where(
                    IdeaVersion.user_id == self.user_id,
                    IdeaVersion.idea_id == body.idea_id,
                    IdeaVersion.number == 1,
                )
            )
            if not selected or not first:
                raise AppError("VERSION_NOT_FOUND", "Select the exact saved published version", 404)
            metadata = selected.evidence_snapshot or state.metadata_json
            origin = "unknown"
            if metadata.get("daily_date"):
                origin = (
                    "daily3_untouched"
                    if fingerprint(first.data) == fingerprint(selected.data)
                    else "daily3_edited"
                )
            elif metadata.get("creator_original"):
                origin = "creator_refined"
            if aware(selected.created_at) > aware(publication.published_at):
                origin = "unknown"
        if publication.data.get("historical"):
            origin = "unknown"
        after = {"idea_id": body.idea_id, "version": version, "origin": origin}
        if before != after:
            publication.idea_id, publication.version, publication.origin = (
                body.idea_id,
                version,
                origin,
            )
            publication.data = {
                **publication.data,
                "match_method": method,
                "attribution_confirmed_at": now().isoformat(),
            }
            self.db.add(
                EngineEvent(
                    user_id=self.user_id,
                    event_key="attribution:" + uid(),
                    kind="publication_attribution_corrected",
                    subject_id=publication.id,
                    data={
                        "before": before,
                        "after": after,
                        "creator_confirmed": creator_confirmed,
                        "issued_reports_rewritten": False,
                    },
                )
            )
            await self.db.flush()
        return {
            "id": publication.id,
            **after,
            "verified": publication.verified,
            "issued_reports_rewritten": False,
        }

    async def observe(self, publication_id, checkpoint, observed_at, metrics, provenance):
        publication = await owned(self.db, Publication, publication_id, self.user_id)
        stored_checkpoint = (
            checkpoint if provenance in {"meta", "apify"} else "manual_" + checkpoint
        )
        age = (aware(observed_at) - aware(publication.published_at)).total_seconds() / 86400
        if aware(observed_at) > now() + timedelta(minutes=5) or age < 0:
            raise AppError(
                "INVALID_OBSERVATION_TIME",
                "Observation must follow publication and cannot be in the future",
                422,
            )
        minimum = {"early": 0, "d7": 7, "d28": 28}[checkpoint]
        if age < minimum:
            raise AppError(
                "OUTCOME_IMMATURE", f"{checkpoint} requires at least {minimum} days", 422
            )
        # A late current snapshot is not a historic day-seven observation.
        if checkpoint in {"d7", "d28"}:
            from app.core.config import get_settings

            grace = get_settings().outcome_capture_grace_hours
            if grace is None:
                raise AppError(
                    "MATURITY_POLICY_UNCONFIRMED",
                    "Configure the approved late-observation window before mature learning",
                    409,
                )
            if age > minimum + grace / 24:
                raise AppError(
                    "MISSED_CHECKPOINT", "Observation is outside the approved capture window", 422
                )
        previous = await self.db.scalar(
            select(Outcome).where(
                Outcome.publication_id == publication.id, Outcome.checkpoint == stored_checkpoint
            )
        )
        if previous:
            return previous
        from app.services.measurements import comparable_metrics, observed_rates

        eligible_metrics = comparable_metrics(publication.baseline, metrics, checkpoint, provenance)
        eligible = (
            publication.verified
            and provenance in {"meta", "apify"}
            and checkpoint in {"d7", "d28"}
            and bool(
                publication.baseline.get("references", {})
                .get(checkpoint, publication.baseline)
                .get("maturity_known")
            )
            and not publication.data.get("historical")
            and bool(eligible_metrics)
        )
        row = Outcome(
            user_id=self.user_id,
            publication_id=publication.id,
            checkpoint=stored_checkpoint,
            observed_at=observed_at,
            data={
                "metrics": metrics,
                "rates": observed_rates(metrics),
                "measurement_version": "measurement-v1",
                "requested_checkpoint": checkpoint,
                "eligible_metrics": eligible_metrics if eligible else [],
                "provenance": provenance,
                "age_days": age,
                "mature": checkpoint in {"d7", "d28"},
                "learning_eligible": eligible,
                "exclusions": []
                if eligible
                else ["unverified_manual_immature_or_unqualified_baseline"],
            },
        )
        self.db.add(row)
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key=f"outcome:{publication.id}:{stored_checkpoint}",
                kind="outcome_observed",
                subject_id=publication.id,
                data={"checkpoint": checkpoint, "learning_eligible": eligible},
            )
        )
        await self.db.flush()
        return row

    async def report(self, kind, start, end):
        if start > end or end >= now().date():
            raise AppError("REPORT_PERIOD", "Issue reports only for completed date ranges", 422)
        prior = await self.db.scalar(
            select(IssuedReport).where(
                IssuedReport.user_id == self.user_id,
                IssuedReport.kind == kind,
                IssuedReport.period_start == start,
                IssuedReport.period_end == end,
            )
        )
        if prior:
            return prior
        publications = (
            await self.db.scalars(select(Publication).where(Publication.user_id == self.user_id))
        ).all()
        selected = [p for p in publications if start <= aware(p.published_at).date() <= end]
        ids = [p.id for p in selected]
        outcomes = (
            (
                await self.db.scalars(
                    select(Outcome).where(
                        Outcome.user_id == self.user_id,
                        Outcome.publication_id.in_(ids),
                        Outcome.checkpoint == ("d7" if kind == "weekly" else "d28"),
                    )
                )
            ).all()
            if ids
            else []
        )
        eligible = [o for o in outcomes if o.data.get("learning_eligible")]
        metrics: dict[str, list[float]] = {}
        for outcome in eligible:
            for key, value in outcome.data["metrics"].items():
                if value is not None:
                    metrics.setdefault(key, []).append(value)
        facts = {
            "period_start": str(start),
            "period_end": str(end),
            "kind": kind,
            "recorded_posts": len(selected),
            "verified_posts": sum(p.verified for p in selected),
            "mature_eligible_outcomes": len(eligible),
            "missing_outcomes": len(selected) - len(outcomes),
            "metrics": {
                key: {"median": median(values), "observations": len(values)}
                for key, values in metrics.items()
            },
            "origin_counts": {
                origin: sum(p.origin == origin for p in selected)
                for origin in {p.origin for p in selected}
            },
            "no_post_period": not selected,
            "pattern_claims": [],
            "peer_comparisons": [],
            "limitations": [
                "Unverified/manual and immature observations excluded from performance claims.",
                "Current-sample baselines are not qualified D7 controls; no causal uplift claim.",
                "Detailed W1-W8/M1-M8 pattern, peer and commercial blocks await their underlying qualified data.",
            ],
        }
        row = IssuedReport(
            user_id=self.user_id,
            kind=kind,
            period_start=start,
            period_end=end,
            facts=facts,
            fingerprint=fingerprint(facts),
        )
        self.db.add(row)
        await self.db.flush()
        return row
