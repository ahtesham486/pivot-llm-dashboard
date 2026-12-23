from datetime import UTC

from sqlalchemy import select

from app.core.config import get_settings
from app.models.entities import ContentIdea, IdeaFeedback, UserMemory, UserSummary, now
from app.schemas.audit import MemoryExtraction


class MemoryService:
    def __init__(self, db, user_id, llm):
        self.db, self.user_id, self.llm = db, user_id, llm
        self.s = get_settings()

    async def retrieve(self, query):
        base = select(UserMemory).where(
            UserMemory.user_id == self.user_id, UserMemory.superseded_by.is_(None)
        )
        relevant = {}
        if self.s.embeddings_enabled and self.db.bind.dialect.name == "postgresql":
            try:
                vector = await self.llm.embed(query)
            except Exception:
                vector = None  # degrade to recency/importance, never fail recall
            if vector is not None:
                distance = UserMemory.embedding.cosine_distance(vector)
                matches = (
                    await self.db.execute(
                        select(UserMemory.id, distance)
                        .where(
                            UserMemory.user_id == self.user_id,
                            UserMemory.superseded_by.is_(None),
                            UserMemory.embedding.is_not(None),
                        )
                        .order_by(distance)
                        .limit(self.s.memory_top_k * 4)
                    )
                ).all()
                relevant = {key: max(0, 1 - float(value)) for key, value in matches}
        rows = (await self.db.scalars(base.order_by(UserMemory.updated_at.desc()).limit(200))).all()
        if relevant:
            ids = {r.id for r in rows}
            rows.extend(
                (await self.db.scalars(base.where(UserMemory.id.in_(set(relevant) - ids)))).all()
            )

        def score(item):
            updated = (
                item.updated_at.replace(tzinfo=UTC)
                if item.updated_at.tzinfo is None
                else item.updated_at
            )
            age = max(0, (now() - updated).total_seconds() / 86400)
            return (
                0.6 * relevant.get(item.id, 0) + 0.25 * item.importance / 5 + 0.15 / (1 + age / 30)
            )

        rows.sort(key=score, reverse=True)
        # Observed snapshots/audit prose are not mature performance learning.
        # Keep them available to the owner's memory UI, but never let them act
        # as qualified priors in subsequent generation prompts.
        rows = [
            row
            for row in rows
            if row.kind != "performance_insight" or row.source.startswith("qualified_outcome:")
        ]
        last_ideas = (
            await self.db.scalars(
                select(ContentIdea)
                .where(ContentIdea.user_id == self.user_id)
                .order_by(ContentIdea.created_at.desc())
                .limit(3)
            )
        ).all()
        return {
            "summary": "\n".join(row.content for row in rows[:30])[:4000],
            "facts": [
                {
                    "id": row.id,
                    "fact_key": row.fact_key,
                    "content": row.content,
                    "kind": row.kind,
                    "importance": row.importance,
                }
                for row in rows[: self.s.memory_top_k]
            ],
            "last_content_ideas": [row.data for row in last_ideas],
        }

    async def update(self, data, source):
        from app.services.redaction import hide_leaders

        data = await hide_leaders(self.db, self.user_id, data)
        existing = await self.retrieve("creator preferences and performance")
        result = await self.llm.generate(
            "memory", {"new_observations": data}, MemoryExtraction, existing
        )
        for fact in result.facts:
            row = await self.db.scalar(
                select(UserMemory)
                .where(UserMemory.user_id == self.user_id, UserMemory.fact_key == fact.fact_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row and row.source == "user_edit":
                continue  # Explicit user corrections take precedence over model extraction.
            if row is None:
                row = UserMemory(user_id=self.user_id, fact_key=fact.fact_key)
                self.db.add(row)
            row.kind, row.content, row.source = fact.kind, fact.content, str(source)[:200]
            row.importance, row.updated_at = fact.importance, now()
            # Flush complete rows before embedding call logging commits the session.
            row.embedding = None
            await self.db.flush()
            if self.s.embeddings_enabled:
                try:
                    row.embedding = await self.llm.embed(fact.content)
                except Exception:
                    row.embedding = None  # backfilled later; fact itself is stored
        summary = await self.db.scalar(
            select(UserSummary).where(UserSummary.user_id == self.user_id)
        )
        if summary:
            summary.content = result.summary
        else:
            self.db.add(UserSummary(user_id=self.user_id, content=result.summary))
        await self.db.commit()
        # Rebuild from authoritative stored facts so user corrections cannot remain
        # contradicted by an older generated summary.
        await self.rebuild_summary()

    async def rebuild_summary(self):
        # Deterministic rebuild ensures a deleted/edited fact is not left in a stale LLM summary.
        rows = (
            await self.db.scalars(
                select(UserMemory)
                .where(UserMemory.user_id == self.user_id, UserMemory.superseded_by.is_(None))
                .order_by(UserMemory.importance.desc(), UserMemory.updated_at.desc())
                .limit(30)
                .execution_options(populate_existing=True)
            )
        ).all()
        content = "\n".join(row.content for row in rows)[:4000]
        summary = await self.db.scalar(
            select(UserSummary).where(UserSummary.user_id == self.user_id)
        )
        if summary:
            summary.content = content
        else:
            self.db.add(UserSummary(user_id=self.user_id, content=content))
        await self.db.commit()

    async def link_performance(self, reels):
        by_url = {r["url"].rstrip("/"): r for r in reels}
        feedback = (
            await self.db.scalars(select(IdeaFeedback).where(IdeaFeedback.user_id == self.user_id))
        ).all()
        for item in feedback:
            url = (item.data.get("posted_reel_url") or "").rstrip("/")
            if url not in by_url:
                continue
            reel = by_url[url]
            item.data = {
                **item.data,
                "performance": {
                    key: reel.get(key)
                    for key in (
                        "shortcode",
                        "play_count",
                        "view_count",
                        "likes_count",
                        "comments_count",
                    )
                },
            }
            key = f"posted_idea.{item.idea_id}"
            memory = await self.db.scalar(
                select(UserMemory).where(
                    UserMemory.user_id == self.user_id, UserMemory.fact_key == key
                )
            )
            if memory is None:
                memory = UserMemory(
                    user_id=self.user_id,
                    fact_key=key,
                    kind="performance_insight",
                    importance=4,
                    source="posted_reel",
                )
                self.db.add(memory)
            memory.content = f"Posted idea {item.idea_id}, reel {reel['shortcode']}: plays={reel.get('play_count')}, views={reel.get('view_count')}, likes={reel.get('likes_count')}, comments={reel.get('comments_count')}. Missing values are unknown."
            memory.embedding, memory.updated_at = None, now()
        await self.db.commit()
        if feedback and by_url:
            await self.rebuild_summary()
