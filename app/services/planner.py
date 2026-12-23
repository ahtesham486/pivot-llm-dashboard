"""Planner wraps cached intelligence. Charges are slot-based, atomic and retry-safe."""

from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import (
    Allowance,
    AllowanceTransaction,
    ContentPlan,
    CreatorProfile,
    PlanSlot,
)
from app.models.entities import InstagramAccount, User, now
from app.services.engine_policy import distribute, validate_plan
from app.services.generation import GenerationService


class PlannerService:
    def __init__(self, db, user_id, run_id=None):
        self.db, self.user_id, self.run_id = db, user_id, run_id

    async def zone(self):
        profile = await self.db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == self.user_id)
        )
        return profile.timezone if profile else "Europe/London"

    async def clock(self):
        return now().astimezone(ZoneInfo(await self.zone()))

    async def account(self):
        from app.services.engine_policy import aware

        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        if not account or aware(account.expires_at) <= now():
            raise AppError(
                "PLATFORM_REASSIGNMENT_REQUIRED",
                "Connect an active Instagram account for this format",
                409,
            )
        return account

    async def allowance(self):
        # Lock user first even when the month row does not yet exist.
        await self.db.scalar(select(User).where(User.id == self.user_id).with_for_update())
        month = (await self.clock()).strftime("%Y-%m")
        row = await self.db.scalar(
            select(Allowance)
            .where(Allowance.user_id == self.user_id, Allowance.month == month)
            .with_for_update()
        )
        if row is None:
            row = Allowance(
                user_id=self.user_id,
                month=month,
                generations=0,
                replacements=0,
                reserved_generations=0,
                reserved_replacements=0,
            )
            self.db.add(row)
            await self.db.flush()
        return row

    async def balance(self):
        row = await self.allowance()
        return {
            "month": row.month,
            "timezone": await self.zone(),
            "generation_limit": 30,
            "replacement_limit": 5,
            "generations_used": row.generations,
            "replacements_used": row.replacements,
            "generations_reserved": row.reserved_generations,
            "replacements_reserved": row.reserved_replacements,
            "generations_remaining": 30 - row.generations - row.reserved_generations,
            "replacements_remaining": 5 - row.replacements - row.reserved_replacements,
        }

    async def reconcile(self):
        today = (await self.clock()).date()
        plans = (
            await self.db.scalars(
                select(ContentPlan).where(
                    ContentPlan.user_id == self.user_id, ContentPlan.status == "active"
                )
            )
        ).all()
        for plan in plans:
            if plan.end_date < today:
                plan.status = "completed"

    async def overlaps(self, start, end, exclude=None):
        await self.reconcile()
        query = select(ContentPlan).where(
            ContentPlan.user_id == self.user_id,
            ContentPlan.status == "active",
            ContentPlan.start_date <= end,
            ContentPlan.end_date >= start,
        )
        if exclude:
            query = query.where(ContentPlan.id != exclude)
        conflict = await self.db.scalar(query)
        if conflict:
            raise AppError(
                "OVERLAPPING_PLAN",
                "Another active plan covers these dates",
                409,
                plan_id=conflict.id,
            )

    async def add_slots(self, plan, dates, quantities, trend_formats):
        # Spread trend reservations across the date sequence, with deterministic positions.
        positions = {
            min(len(dates) - 1, int((i + 0.5) * len(dates) / len(trend_formats))): fmt
            for i, fmt in enumerate(trend_formats)
        }
        formats = iter(distribute(quantities))
        for i, day in enumerate(dates):
            is_trend = i in positions
            self.db.add(
                PlanSlot(
                    user_id=self.user_id,
                    plan_id=plan.id,
                    publish_date=day,
                    format=positions[i] if is_trend else next(formats),
                    platforms=plan.data["platforms"],
                    is_trend=is_trend,
                    generation_state="pending",
                    production_status="idea_ready",
                )
            )
        await self.db.flush()

    async def create(self, body):
        await self.account()
        today = (await self.clock()).date()
        if body.start_date < today:
            raise AppError("PAST_PLAN", "Start date must be today or later", 422)
        await self.db.scalar(select(User).where(User.id == self.user_id).with_for_update())
        dates = validate_plan(
            body.start_date,
            body.end_date,
            body.publishing_days,
            body.quantities,
            body.trend_formats,
        )
        await self.overlaps(body.start_date, body.end_date)
        balance = await self.balance()
        if sum(body.quantities.values()) > balance["generations_remaining"]:
            raise AppError(
                "PLANNER_ALLOWANCE",
                "Immediate recommendations exceed remaining monthly allowance",
                429,
                balance=balance,
            )
        plan = ContentPlan(
            user_id=self.user_id,
            start_date=body.start_date,
            end_date=body.end_date,
            status="active",
            timezone=await self.zone(),
            data=body.model_dump(mode="json"),
        )
        self.db.add(plan)
        await self.db.flush()
        await self.add_slots(plan, dates, body.quantities, body.trend_formats)
        return await self.view(plan.id)

    async def view(self, plan_id):
        await self.reconcile()
        plan = await owned(self.db, ContentPlan, plan_id, self.user_id)
        slots = (
            await self.db.scalars(
                select(PlanSlot)
                .where(PlanSlot.plan_id == plan_id, PlanSlot.user_id == self.user_id)
                .order_by(PlanSlot.publish_date, PlanSlot.created_at)
            )
        ).all()
        today = (await self.clock()).date()
        connected = bool(
            await self.db.scalar(
                select(InstagramAccount.id).where(InstagramAccount.user_id == self.user_id)
            )
        )
        result = []
        for slot in slots:
            expired = not slot.idea_id and (slot.publish_date < today or plan.status == "completed")
            eligible = (
                plan.status == "active"
                and not expired
                and not slot.idea_id
                and (not slot.is_trend or today >= slot.publish_date - timedelta(days=3))
                and connected
            )
            result.append(
                {
                    "id": slot.id,
                    "publish_date": str(slot.publish_date),
                    "format": slot.format,
                    "platforms": slot.platforms,
                    "trend": slot.is_trend,
                    "eligible_from": str(slot.publish_date - timedelta(days=3))
                    if slot.is_trend
                    else None,
                    "eligible_now": eligible,
                    "generation_state": slot.generation_state,
                    "status": "expired"
                    if expired
                    else "trend_slot"
                    if slot.is_trend and not slot.idea_id
                    else slot.production_status,
                    "idea_id": slot.idea_id,
                    "error": slot.error,
                    "platform_reassignment_required": not connected,
                    "verified_publication": False,
                }
            )
        return {
            "id": plan.id,
            "start_date": str(plan.start_date),
            "end_date": str(plan.end_date),
            "status": plan.status,
            "timezone": plan.timezone,
            "settings": plan.data,
            "slots": result,
        }

    async def extend(self, plan_id, body):
        plan = await owned(self.db, ContentPlan, plan_id, self.user_id)
        if plan.status != "active" or plan.end_date < (await self.clock()).date():
            raise AppError("PLAN_READ_ONLY", "Only active plans can be extended", 409)
        if body.end_date <= plan.end_date or (body.end_date - plan.start_date).days >= 31:
            raise AppError(
                "PLAN_EXTENSION", "Extend forward within 31 days of the original start", 422
            )
        await self.overlaps(plan.start_date, body.end_date, plan.id)
        old_slots = (
            await self.db.scalars(select(PlanSlot).where(PlanSlot.plan_id == plan.id))
        ).all()
        from app.services.engine_policy import slot_dates

        dates = slot_dates(
            plan.end_date + timedelta(days=1), body.end_date, plan.data["publishing_days"]
        )
        if (
            not dates
            or sum(body.quantities.values()) != len(dates) - len(body.trend_formats)
            or any(n < 0 for n in body.quantities.values())
        ):
            raise AppError(
                "FORMAT_TOTAL", "Extension format quantities must match new immediate slots", 422
            )
        if plan.data["approach"] == "batch" and body.trend_formats:
            raise AppError("BATCH_TRENDS", "Batch plans cannot add trend slots", 422)
        if (
            sum(s.is_trend for s in old_slots) + len(body.trend_formats)
            > (len(old_slots) + len(dates)) // 5
        ):
            raise AppError("TREND_SLOT_LIMIT", "Extension exceeds revised 20% trend ceiling", 422)
        balance = await self.balance()
        if sum(body.quantities.values()) > balance["generations_remaining"]:
            raise AppError("PLANNER_ALLOWANCE", "Extension exceeds allowance", 429)
        await self.add_slots(plan, dates, body.quantities, body.trend_formats)
        plan.end_date = body.end_date
        return await self.view(plan.id)

    async def patch_slot(self, slot_id, body):
        slot = await owned(self.db, PlanSlot, slot_id, self.user_id)
        plan = await owned(self.db, ContentPlan, slot.plan_id, self.user_id)
        if plan.status != "active" or plan.end_date < (await self.clock()).date():
            raise AppError("PLAN_READ_ONLY", "Completed/archived plans cannot be edited", 409)
        warnings = []
        if body.publish_date:
            if not plan.start_date <= body.publish_date <= plan.end_date:
                raise AppError("OUTSIDE_PLAN", "Move dates within original plan period", 422)
            if slot.idea_id and slot.is_trend and body.publish_date != slot.publish_date:
                warnings.append(
                    "Trend recommendation preserved; relevance at the new date needs review."
                )
            slot.publish_date = body.publish_date
        if body.format:
            if slot.idea_id and body.format != slot.format:
                raise AppError(
                    "REPLACEMENT_REQUIRED",
                    "Changing a generated format requires a replacement",
                    409,
                )
            await self.account()
            slot.format = body.format
        if body.platforms is not None:
            await self.account()
            slot.platforms = body.platforms
        if body.status:
            if not slot.idea_id:
                raise AppError(
                    "NO_RECOMMENDATION",
                    "Generate a recommendation before changing production status",
                    409,
                )
            slot.production_status = body.status
        await self.db.flush()
        return {
            "slot_id": slot.id,
            "warnings": warnings,
            "charged": False,
            "plan": await self.view(plan.id),
        }

    async def reserve(self, slot, replacement, request_key):
        kind = "replacement" if replacement else "generation"
        key = f"replace:{slot.id}:{request_key}" if replacement else f"first:{slot.id}"
        tx = await self.db.scalar(
            select(AllowanceTransaction)
            .where(
                AllowanceTransaction.user_id == self.user_id,
                AllowanceTransaction.transaction_key == key,
            )
            .with_for_update()
        )
        if tx and tx.status == "charged":
            return tx, None
        if tx and tx.status == "reserved":
            # A worker retry resumes its own reservation rather than charging twice.
            row = await self.db.scalar(
                select(Allowance)
                .where(Allowance.user_id == self.user_id, Allowance.month == tx.month)
                .with_for_update()
            )
            return tx, row
        row = await self.allowance()
        used = row.replacements if replacement else row.generations
        reserved = row.reserved_replacements if replacement else row.reserved_generations
        if used + reserved >= (5 if replacement else 30):
            raise AppError("PLANNER_ALLOWANCE", "No remaining allowance this calendar month", 429)
        if replacement:
            row.reserved_replacements += 1
        else:
            row.reserved_generations += 1
        if tx:
            tx.month, tx.status = row.month, "reserved"
        else:
            tx = AllowanceTransaction(
                user_id=self.user_id,
                transaction_key=key,
                slot_id=slot.id,
                month=row.month,
                kind=kind,
                status="reserved",
            )
            self.db.add(tx)
        await self.db.commit()
        return tx, row

    async def finish_charge(self, tx, row, success):
        await self.db.refresh(row, with_for_update=True)
        await self.db.refresh(tx, with_for_update=True)
        if tx.status != "reserved":
            return
        actual_month = (await self.clock()).strftime("%Y-%m")
        if success and tx.month != actual_month:
            # Charge the month in which the recommendation is saved, even if a
            # provider call crossed midnight at a calendar-month boundary.
            current = await self.allowance()
            is_replacement = tx.kind == "replacement"
            used = current.replacements if is_replacement else current.generations
            reserved = (
                current.reserved_replacements if is_replacement else current.reserved_generations
            )
            if used + reserved >= (5 if is_replacement else 30):
                raise AppError(
                    "PLANNER_ALLOWANCE", "New calendar month has no remaining allowance", 429
                )
            if is_replacement:
                row.reserved_replacements -= 1
                current.replacements += 1
            else:
                row.reserved_generations -= 1
                current.generations += 1
            tx.month, tx.status = actual_month, "charged"
            return
        if tx.kind == "replacement":
            row.reserved_replacements -= 1
            if success:
                row.replacements += 1
        else:
            row.reserved_generations -= 1
            if success:
                row.generations += 1
        tx.status = "charged" if success else "released"

    async def generate_slot(self, slot_id, body, request_key):
        await self.account()
        slot = await owned(self.db, PlanSlot, slot_id, self.user_id)
        plan = await owned(self.db, ContentPlan, slot.plan_id, self.user_id)
        today = (await self.clock()).date()
        if plan.status != "active" or plan.end_date < today or slot.publish_date < today:
            raise AppError("SLOT_EXPIRED", "Expired/archived slots cannot generate", 409)
        if body.replacement:
            if not slot.idea_id or slot.production_status not in {"idea_ready", "in_production"}:
                raise AppError(
                    "REPLACEMENT_NOT_ALLOWED",
                    "Only generated Idea Ready/In Production slots can be replaced",
                    409,
                )
        elif slot.idea_id:
            return {"slot_id": slot.id, "idea_id": slot.idea_id, "already_generated": True}
        if slot.is_trend and not body.replacement and today < slot.publish_date - timedelta(days=3):
            raise AppError(
                "TREND_TOO_EARLY", "Trend slots unlock three days before their current date", 409
            )
        generator = GenerationService(self.db, self.user_id, self.run_id)
        lane = "trend" if slot.is_trend and not body.evergreen else "own"
        if lane == "trend" and not await generator.evidence("trend"):
            return {
                "slot_id": slot.id,
                "status": "no_suitable_trend",
                "charged": False,
                "can_choose_evergreen": True,
            }
        if lane == "own" and not await generator.evidence("own"):
            lane = "leader"
        siblings = (
            await self.db.scalars(
                select(PlanSlot).where(PlanSlot.plan_id == plan.id, PlanSlot.idea_id.is_not(None))
            )
        ).all()
        from app.models.entities import ContentIdea
        from app.services.versions import VersionService

        previous_idea, previous_state = (
            (await VersionService(self.db, self.user_id).state(slot.idea_id))
            if body.replacement
            else (None, None)
        )
        if previous_state and previous_state.regenerations >= 3:
            raise AppError(
                "REGENERATION_LIMIT",
                "This idea lineage has used its three model regenerations",
                429,
            )

        exclude = [
            item.data
            for sid in siblings
            if sid.id != slot.id and (item := await self.db.get(ContentIdea, sid.idea_id))
        ]
        tx, allowance = await self.reserve(slot, body.replacement, request_key)
        if allowance is None:
            return {"slot_id": slot.id, "idea_id": slot.idea_id, "already_generated": True}
        old_id = slot.idea_id
        target_format = body.format or slot.format
        transaction_id, transaction_month = tx.id, tx.month
        try:
            data = await generator.generate(
                lane, target_format, instruction=body.instruction, exclude=exclude
            )
            if body.replacement:
                from app.models.engine import IdeaVersion
                from app.models.entities import AuditRun

                if previous_state is None or previous_idea is None:
                    raise AppError("IDEA_NOT_FOUND", "Replacement requires an existing idea", 409)

                if (
                    self.run_id
                    and await self.db.scalar(
                        select(AuditRun.status).where(AuditRun.id == self.run_id)
                    )
                    == "cancelled"
                ):
                    raise AppError("CANCELLED", "Replacement cancelled; original preserved", 409)
                for field in previous_state.locks:
                    if field not in data["content"]:
                        raise AppError(
                            "LOCKED_FORMAT_CONFLICT",
                            "Unlock incompatible elements before changing format",
                            409,
                        )
                    data["content"][field] = previous_idea.data[field]
                previous_state.format = target_format
                await VersionService(self.db, self.user_id).append(
                    previous_idea,
                    previous_state,
                    data["content"],
                    "planner_replacement",
                    instruction=body.instruction,
                )
                previous_state.regenerations += 1
                previous_state.source = lane
                previous_state.metadata_json = {
                    **previous_state.metadata_json,
                    "evidence": data["evidence"],
                    "rationale": data["rationale"],
                    "category": data["category"],
                }
                version = await self.db.scalar(
                    select(IdeaVersion).where(
                        IdeaVersion.idea_id == old_id,
                        IdeaVersion.number == previous_state.current_version,
                    )
                )
                if version is None:
                    raise AppError("VERSION_NOT_FOUND", "Replacement version was not saved", 409)
                version.evidence_snapshot = {
                    "source": lane,
                    "format": target_format,
                    **previous_state.metadata_json,
                }
                idea = previous_idea
            else:
                idea = await generator.save(data, metadata={"plan_id": plan.id, "slot_id": slot.id})
            slot.idea_id, slot.generation_state, slot.error = idea.id, "generated", None
            slot.format = target_format
            await self.finish_charge(tx, allowance, True)
            await self.db.commit()
            return {
                "slot_id": slot.id,
                "idea_id": idea.id,
                "charged": True,
                "allowance_month": tx.month,
            }
        except Exception as exc:
            await self.db.rollback()
            slot = await owned(self.db, PlanSlot, slot_id, self.user_id)
            tx = await self.db.get(AllowanceTransaction, transaction_id)
            allowance = await self.db.scalar(
                select(Allowance).where(
                    Allowance.user_id == self.user_id, Allowance.month == transaction_month
                )
            )
            await self.finish_charge(tx, allowance, False)
            slot.error = exc.code if isinstance(exc, AppError) else "GENERATION_FAILED"
            if not old_id:
                slot.generation_state = "failed"
            await self.db.commit()
            raise

    async def generate_plan(self, plan_id):
        from app.schemas.engine import SlotGenerateInput

        await owned(self.db, ContentPlan, plan_id, self.user_id)
        slots = (
            await self.db.scalars(
                select(PlanSlot)
                .where(
                    PlanSlot.plan_id == plan_id,
                    PlanSlot.user_id == self.user_id,
                    PlanSlot.is_trend.is_(False),
                    PlanSlot.idea_id.is_(None),
                )
                .order_by(PlanSlot.publish_date)
            )
        ).all()
        results = []
        for slot in slots:
            try:
                results.append(
                    await self.generate_slot(slot.id, SlotGenerateInput(), f"plan:{plan_id}")
                )
            except AppError as exc:
                results.append({"slot_id": slot.id, "error": exc.code, "charged": False})
                if exc.code == "PLANNER_ALLOWANCE":
                    break
        return {"plan": await self.view(plan_id), "results": results}
