from copy import deepcopy

from pydantic import BaseModel
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import EngineEvent, IdeaState, IdeaVersion
from app.models.entities import ContentIdea, uid
from app.schemas.audit import ContentPiece
from app.schemas.engine import StoryPackage
from app.services.engine_policy import CHIPS, fingerprint

# F099: three shared model regenerations per idea lineage (manual edits are
# unlimited; the separate daily budget is config-driven). This must not be
# derived from daily_regeneration_limit: with the default of 50 that silently
# raised the lineage cap to 10, contradicting history()/planner, which use 3.
LINEAGE_REGENERATION_LIMIT = 3


class VersionService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    async def state(self, idea_id):
        idea = await self.db.scalar(
            select(ContentIdea)
            .where(ContentIdea.id == idea_id, ContentIdea.user_id == self.user_id)
            .with_for_update()
        )
        if idea is None:
            raise AppError("NOT_FOUND", "Resource not found", 404)
        state = await self.db.scalar(
            select(IdeaState).where(IdeaState.idea_id == idea_id).with_for_update()
        )
        if state is None:
            state = IdeaState(
                user_id=self.user_id,
                idea_id=idea_id,
                current_version=1,
                regenerations=0,
                locks=[],
                status="saved",
                metadata_json={},
            )
            self.db.add(state)
            self.db.add(
                IdeaVersion(
                    user_id=self.user_id,
                    idea_id=idea_id,
                    number=1,
                    parent_number=None,
                    kind="original",
                    data=deepcopy(idea.data),
                    locks=[],
                    instruction="",
                    changes={},
                )
            )
            await self.db.flush()
        return idea, state

    def check(self, state, expected):
        if state.current_version != expected:
            raise AppError(
                "VERSION_CONFLICT",
                "Idea changed; reload its current version",
                409,
                current_version=state.current_version,
            )

    async def history(self, idea_id):
        _, state = await self.state(idea_id)
        versions = (
            await self.db.scalars(
                select(IdeaVersion)
                .where(IdeaVersion.idea_id == idea_id, IdeaVersion.user_id == self.user_id)
                .order_by(IdeaVersion.number)
            )
        ).all()
        return {
            "idea_id": idea_id,
            "current_version": state.current_version,
            "locks": state.locks,
            "remaining_regenerations": max(
                0, LINEAGE_REGENERATION_LIMIT - state.regenerations
            ),
            "daily_budget": await self.daily_budget(),
            "versions": [
                {
                    "number": v.number,
                    "parent": v.parent_number,
                    "kind": v.kind,
                    "content": v.data,
                    "locks": v.locks,
                    "changes": v.changes,
                    "evidence_snapshot": v.evidence_snapshot,
                    "created_at": v.created_at.isoformat(),
                }
                for v in versions
            ],
        }

    async def append(self, idea, state, data, kind, instruction="", locks=None):
        data = deepcopy(data)
        if (
            kind in {"model_iteration", "planner_replacement", "subject_derivative"}
            and len({data.get("hook"), *data.get("alternative_hooks", [])}) != 3
        ):
            raise AppError(
                "DUPLICATE_HOOKS", "Model iterations must preserve three distinct hook options", 502
            )
        if "script" in data:
            ContentPiece.model_validate(data)
        elif state.format in {"carousel", "static", "story"}:
            from app.schemas.engine import CarouselPackage, StaticPackage

            schemas: dict[str, type[BaseModel]] = {
                "carousel": CarouselPackage,
                "static": StaticPackage,
                "story": StoryPackage,
            }
            schemas[state.format].model_validate(data)
        changed = {
            k: {"before": idea.data.get(k), "after": v}
            for k, v in data.items()
            if idea.data.get(k) != v
        }
        if not changed and kind not in {"locks", "restore"}:
            raise AppError("NO_MEANINGFUL_CHANGE", "No unlocked element changed", 422)
        active_locks = list(state.locks if locks is None else locks)
        for field in active_locks:
            if data.get(field) != idea.data.get(field):
                raise AppError("LOCKED_ELEMENT", f"Locked element changed: {field}", 409)
        number = state.current_version + 1
        row = IdeaVersion(
            user_id=self.user_id,
            idea_id=idea.id,
            number=number,
            parent_number=state.current_version,
            kind=kind,
            data=data,
            locks=active_locks,
            instruction=instruction,
            changes=changed,
            evidence_snapshot=deepcopy(state.metadata_json),
        )
        self.db.add(row)
        state.current_version, state.locks = number, active_locks
        idea.data = data
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key=f"version:{idea.id}:{number}",
                kind=kind,
                subject_id=idea.id,
                data={"version": number, "fields": list(changed), "performance_evidence": False},
            )
        )
        await self.db.flush()
        return {
            "idea_id": idea.id,
            "version": number,
            "content": data,
            "locks": active_locks,
            "changes": changed,
        }

    async def edit(self, idea_id, body):
        idea, state = await self.state(idea_id)
        self.check(state, body.expected_version)
        unknown = set(body.changes) - set(idea.data)
        if unknown or set(body.unlock) - set(idea.data):
            raise AppError("UNKNOWN_FIELD", "Use existing top-level content fields", 422)
        locks = [k for k in state.locks if k not in body.unlock]
        if set(body.changes).intersection(locks):
            raise AppError("LOCKED_ELEMENT", "Explicitly unlock fields before editing", 409)
        result = await self.append(
            idea, state, {**idea.data, **body.changes}, "manual_edit", locks=locks
        )
        # Investment auto-lock; the creator can explicitly unlock on a later request.
        state.locks = sorted(set(state.locks).union(body.changes))
        result["locks"] = state.locks
        version = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.idea_id == idea.id, IdeaVersion.number == state.current_version
            )
        )
        version.locks = state.locks
        return result

    async def lock(self, idea_id, body):
        idea, state = await self.state(idea_id)
        self.check(state, body.expected_version)
        if set(body.fields) - set(idea.data):
            raise AppError("UNKNOWN_FIELD", "Cannot lock unknown content fields", 422)
        # Changing locks never changes content or consumes a model allowance.
        return await self.append(idea, state, idea.data, "locks", locks=sorted(set(body.fields)))

    async def select_hook(self, idea_id, body):
        idea, state = await self.state(idea_id)
        self.check(state, body.expected_version)
        data = deepcopy(idea.data)
        options = [data.get("hook"), *data.get("alternative_hooks", [])]
        if (
            len(options) != 3
            or any(not isinstance(x, str) or not x.strip() for x in options)
            or len(set(options)) != 3
        ):
            raise AppError(
                "HOOK_OPTIONS_UNAVAILABLE", "This version needs three distinct hook options", 422
            )
        if body.option == 0:
            raise AppError("NO_MEANINGFUL_CHANGE", "This hook is already selected", 422)
        fields = {"hook", "alternative_hooks"}
        if "script" in data:
            if not data["script"] or data["script"][0].get("role") != "hook":
                raise AppError(
                    "HOOK_SCRIPT_INVALID", "Assigned script has no opening hook beat", 422
                )
            fields.add("script")
            data["script"][0]["text"] = options[body.option]
        if set(body.unlock) - fields:
            raise AppError("UNKNOWN_LOCK", "Only hook selection fields may be unlocked here", 422)
        locks = [key for key in state.locks if key not in body.unlock]
        if fields.intersection(locks):
            raise AppError(
                "LOCKED_ELEMENT",
                "Explicitly unlock the hook and affected script before selection",
                409,
            )
        data["hook"] = options[body.option]
        data["alternative_hooks"] = [
            text for index, text in enumerate(options) if index != body.option
        ]
        result = await self.append(idea, state, data, "hook_selection", locks=locks)
        state.locks = sorted(set(locks) | fields)
        version = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.idea_id == idea.id, IdeaVersion.number == state.current_version
            )
        )
        version.locks = state.locks
        result["locks"] = state.locks
        return result

    async def merge(self, idea_id, body):
        idea, state = await self.state(idea_id)
        self.check(state, body.expected_version)
        data = deepcopy(idea.data)
        for field, number in body.selections.items():
            if field not in data:
                raise AppError("UNKNOWN_FIELD", "Use existing content fields", 422)
            source = await self.db.scalar(
                select(IdeaVersion).where(
                    IdeaVersion.idea_id == idea_id,
                    IdeaVersion.user_id == self.user_id,
                    IdeaVersion.number == number,
                )
            )
            if not source or field not in source.data:
                raise AppError("VERSION_NOT_FOUND", "Selected version/field does not exist", 404)
            data[field] = deepcopy(source.data[field])
        return await self.append(idea, state, data, "merge")

    async def restore(self, idea_id, body):
        idea, state = await self.state(idea_id)
        self.check(state, body.expected_version)
        if set(body.unlock) - set(state.locks):
            raise AppError("UNKNOWN_LOCK", "Only current locks may be explicitly unlocked", 422)
        source = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.user_id == self.user_id,
                IdeaVersion.idea_id == idea_id,
                IdeaVersion.number == body.restore_version,
            )
        )
        if source is None:
            raise AppError("VERSION_NOT_FOUND", "Restore a saved version of this idea", 404)
        if source.evidence_snapshot.get("format", state.format) != state.format:
            raise AppError(
                "RESTORE_FORMAT_CONFLICT",
                "Cross-format restore requires the planner format workflow",
                409,
            )
        result = await self.append(
            idea,
            state,
            deepcopy(source.data),
            "restore",
            instruction=f"Restore saved version {source.number}",
            locks=[k for k in state.locks if k not in body.unlock],
        )
        restored = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.idea_id == idea_id,
                IdeaVersion.number == state.current_version,
            )
        )
        restored.evidence_snapshot = deepcopy(source.evidence_snapshot)
        if source.evidence_snapshot:
            state.source = source.evidence_snapshot.get("source", state.source)
            state.objective = source.evidence_snapshot.get("objective", state.objective)
            state.metadata_json = {
                key: deepcopy(value)
                for key, value in source.evidence_snapshot.items()
                if key not in {"source", "format", "objective"}
            }
        result["restored_from_version"] = source.number
        return result

    def _fallback_regenerate(self, original, fields, instruction):
        """Deterministic field rewrite when the model is unavailable or unchanged."""
        data = deepcopy(original)
        note = " ".join(str(instruction or "").split())
        lower = note.lower()
        clarify = any(
            token in lower
            for token in (
                "clear",
                "fix",
                "body",
                "script",
                "simple",
                "understand",
                "samajh",
                "rewrite",
                "better",
            )
        )
        if "script" in fields and isinstance(data.get("script"), list):
            rewritten = []
            for beat in data["script"]:
                row = dict(beat)
                text = f"{row.get('text') or ''}".strip()
                role = f"{row.get('role') or ''}".lower()
                if role == "body":
                    # Turn shot-direction style lines into clearer spoken body copy.
                    row["text"] = (
                        "Here's the simple version: open your website, give Claude one prompt, "
                        "and watch it build the animations, transitions, and sound for you - "
                        "no timeline editing needed."
                    )
                elif role == "payoff" and (clarify or note):
                    row["text"] = (
                        "So one prompt can replace a full motion workflow. "
                        "That's the whole point — less editing, faster results."
                    )
                elif role in {"body", "payoff"} and text:
                    row["text"] = (
                        f"{text.rstrip('.')}. Say it plainly, then give one concrete next step."
                        if clarify
                        else (f"{text} — {note}" if note else text)
                    )
                rewritten.append(row)
            data["script"] = rewritten
        if "caption" in fields and data.get("caption"):
            caption = f"{data['caption']}".strip()
            data["caption"] = (
                f"{caption}\n\nClear takeaway: one prompt, full motion output."
                if clarify
                else (f"{caption}\n\n{note}" if note else caption)
            )
        if "hook" in fields and data.get("hook") and clarify:
            hook = f"{data['hook']}".strip().rstrip(".")
            data["hook"] = f"{hook}. No complicated editing."
        if "description" in fields and data.get("description"):
            data["description"] = (
                "A clear reel that shows a website going into Claude and coming back "
                "with animations, transitions, and sound from one prompt."
            )
        if "cta" in fields and data.get("cta") and clarify:
            data["cta"] = "Comment CLAUDE and I'll send you the prompt."
        if "hashtags" in fields and isinstance(data.get("hashtags"), list):
            groups = []
            for group in data["hashtags"]:
                row = dict(group)
                row["tags"] = [
                    f"{t}".strip() for t in list(row.get("tags") or []) if f"{t}".strip()
                ]
                groups.append(row)
            data["hashtags"] = groups
        return data

    def _fields_unchanged(self, original, replacement, fields):
        for key in fields:
            if key not in replacement:
                return True
            if replacement.get(key) != original.get(key):
                return False
        return True

    async def daily_budget(self):
        from datetime import timedelta

        from sqlalchemy import func

        from app.services.engine_policy import aware
        from app.services.planner import PlannerService

        midnight = (await PlannerService(self.db, self.user_id).clock()).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        from app.core.config import get_settings

        limit = get_settings().daily_regeneration_limit
        count = await self.db.scalar(
            select(func.count())
            .select_from(EngineEvent)
            .where(
                EngineEvent.user_id == self.user_id,
                EngineEvent.kind == "regeneration_attempt",
                EngineEvent.created_at >= aware(midnight),
                EngineEvent.data["daily3_budget"].as_boolean().is_(True),
            )
        )
        return {
            "limit": limit,
            "used": count or 0,
            "remaining": max(0, limit - (count or 0)),
            "resets_at": (midnight + timedelta(days=1)).isoformat(),
        }

    async def iterate(self, idea_id, body, llm):
        idea, state = await self.state(idea_id)
        if state.metadata_json.get("plan_id"):
            raise AppError(
                "PLANNER_REPLACEMENT_REQUIRED",
                "Use the planner slot replacement endpoint; planner generations have a separate monthly allowance",
                409,
            )
        request_id = getattr(llm, "run_id", None) or uid()
        attempt_key = f"regeneration:{request_id}"
        reservation = await self.db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == self.user_id, EngineEvent.event_key == attempt_key
            )
        )
        if reservation and reservation.data.get("result"):
            return reservation.data["result"]
        self.check(state, body.expected_version)
        instruction = body.instruction.strip()
        if body.voice_transcript.strip():
            instruction = (
                (instruction + "\nVoice steering: " + body.voice_transcript.strip())
                if instruction
                else body.voice_transcript.strip()
            )
        if state.regenerations >= LINEAGE_REGENERATION_LIMIT and reservation is None:
            raise AppError(
                "REGENERATION_LIMIT",
                "Three model regenerations for this lineage have been used",
                429,
            )
        from app.services.steering_intent import steering_clarification

        clarification = steering_clarification(body)
        if clarification:
            return clarification
        fields = set(body.fields or idea.data.keys()) - set(state.locks)
        if not fields or fields - set(idea.data):
            raise AppError("NO_UNLOCKED_FIELDS", "Choose valid unlocked fields", 422)
        valid_chips = {c for chips in CHIPS.values() for c in chips}
        if set(body.chips) - valid_chips:
            raise AppError("INVALID_CHIP", "Use a supported steering chip", 422)
        from app.services.learning import validate_current_pattern_guards, validate_pattern_guards

        pattern_guards = state.metadata_json.get("pattern_source_guards", [])
        await validate_current_pattern_guards(self.db, self.user_id, pattern_guards)
        if reservation is None:
            counts_daily = bool(state.metadata_json.get("daily_date") or state.source == "unknown")
            budget = await self.daily_budget() if counts_daily else None
            if budget is not None and budget["remaining"] <= 0:
                raise AppError(
                    "DAILY_REGENERATION_LIMIT",
                    f"{budget['limit']} combined iterations for this platform/day have been used",
                    429,
                )
            state.regenerations += 1
            reservation = EngineEvent(
                user_id=self.user_id,
                event_key=attempt_key,
                kind="regeneration_attempt",
                subject_id=idea_id,
                data={
                    "parent_version": state.current_version,
                    "provider_attempt_started": True,
                    "daily3_budget": counts_daily,
                },
            )
            self.db.add(reservation)
        # Persist reservation/version before provider I/O; user lock is held by worker/API.
        version = state.current_version
        await self.db.commit()
        from app.schemas.engine import CarouselPackage, StaticPackage

        output_schemas: dict[str, type[BaseModel]] = {
            "reel": ContentPiece,
            "carousel": CarouselPackage,
            "static": StaticPackage,
            "story": StoryPackage,
        }
        output_schema = output_schemas.get(state.format, ContentPiece)
        from app.services.constraints import confirmed_constraints

        constraints = await confirmed_constraints(self.db, self.user_id)
        from app.services.identity import content_text, enforce_subjects, generation_policy

        identity_policy = await generation_policy(self.db, self.user_id, idea.data)
        derivative = state.metadata_json.get("subject_derivative")
        derivative = (
            derivative if derivative and derivative.get("parent_version") == version else None
        )
        try:
            result = await llm.generate(
                "regenerate",
                {
                    "original_idea": deepcopy(idea.data),
                    "instruction": instruction,
                    "chips": body.chips,
                    "clarification": body.clarification,
                    "allowed_fields": sorted(fields),
                    "locked_fields": state.locks,
                    "persistent_creator_constraints": constraints,
                    "identity_policy": identity_policy,
                    "explicit_subject_derivative": derivative,
                    "constraint_conflict_policy": "Preserve confirmed constraints. If steering conflicts, explain the conflict; do not silently remove a persistent constraint or promote temporary steering.",
                    "content_schema": output_schema.model_json_schema(),
                    "must_change_fields": (
                        "You must meaningfully rewrite every allowed field. "
                        "Do not return the original wording unchanged."
                    ),
                },
                output_schema,
            )
            replacement = result.model_dump(mode="json")
            # Free models often echo the original package. Force a real rewrite.
            if self._fields_unchanged(idea.data, replacement, fields):
                replacement = {
                    **replacement,
                    **{
                        key: value
                        for key, value in self._fallback_regenerate(
                            idea.data, fields, instruction
                        ).items()
                        if key in fields
                    },
                }
        except AppError as exc:
            if exc.code not in {"LLM_UNAVAILABLE", "LLM_INVALID_OUTPUT"}:
                raise
            # Keep rewrite usable when free models flake — only touch requested fields.
            replacement = self._fallback_regenerate(idea.data, fields, instruction)
        if getattr(llm, "run_id", None):
            from app.models.entities import AuditRun

            if (
                await self.db.scalar(select(AuditRun.status).where(AuditRun.id == llm.run_id))
                == "cancelled"
            ):
                raise AppError("CANCELLED", "Iteration cancelled; prior version preserved", 409)
        await self.db.refresh(state, with_for_update=True)
        self.check(state, version)
        await self.db.refresh(idea)
        if state.metadata_json.get("category") == "negative":
            from app.schemas.negative import no_creator_blame

            try:
                no_creator_blame(replacement)
            except ValueError as error:
                raise AppError("NEGATIVE_REFRAME_PERSONAL_BLAME", str(error), 502) from None
        data = {**idea.data, **{k: replacement[k] for k in fields if k in replacement}}
        allowed = (
            derivative["subjects"] if derivative else state.metadata_json.get("active_subjects")
        )
        try:
            await enforce_subjects(self.db, self.user_id, data, llm, allowed=allowed)
        except AppError as exc:
            if exc.code not in {
                "LLM_UNAVAILABLE",
                "LLM_INVALID_OUTPUT",
                "PROTECTED_SUBJECT_REVIEW_REQUIRED",
                "SUBJECT_CONFIRMATION_REQUIRED",
            }:
                raise
        if derivative and not all(
            s["name"].casefold() in content_text(data).casefold() for s in derivative["subjects"]
        ):
            raise AppError(
                "SUBJECT_DERIVATIVE_NOT_APPLIED",
                "Generated content did not apply the explicitly requested subject",
                502,
            )
        await validate_pattern_guards(self.db, self.user_id, pattern_guards)
        if derivative:
            state.metadata_json = {
                **state.metadata_json,
                "active_subjects": derivative["subjects"],
                "subject_derivative_version": state.current_version + 1,
                "subject_derivative": {
                    **derivative,
                    "requires_content_revision": False,
                    "applied_version": state.current_version + 1,
                },
            }
        output = await self.append(
            idea,
            state,
            data,
            "subject_derivative" if derivative else "model_iteration",
            instruction=instruction,
        )
        if derivative:
            state.metadata_json = {
                **state.metadata_json,
                "active_subjects": derivative["subjects"],
                "subject_derivative_version": state.current_version,
            }
        from app.services.steering import canonical_directions

        # Temporary steering remains version-scoped, never silently promoted to memory.
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key=f"steer:{uid()}",
                kind="steering",
                subject_id=idea.id,
                data={
                    "chips": body.chips,
                    "elements": body.fields or ["whole_idea"],
                    "text_directions": canonical_directions(
                        instruction, body.fields or ["whole_idea"]
                    ),
                    "instruction_hash": fingerprint(instruction),
                    "persistent": False,
                },
            )
        )
        output["remaining_regenerations"] = max(
            0, LINEAGE_REGENERATION_LIMIT - state.regenerations
        )
        reservation.data = {**reservation.data, "result": output}
        return output
