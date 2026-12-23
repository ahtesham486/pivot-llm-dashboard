"""Use actual successful provider receipts; fixtures/legacy analyses stay unverified."""

from sqlalchemy import select

from app.models.entities import LLMCall


async def call_provenance(db, user_id, run_id, task, since):
    row = await db.scalar(
        select(LLMCall)
        .where(
            LLMCall.user_id == user_id,
            LLMCall.run_id == run_id,
            LLMCall.task == task,
            LLMCall.success.is_(True),
            LLMCall.created_at >= since,
        )
        .order_by(LLMCall.created_at.desc())
        .limit(1)
    )
    return {
        "llm_call_id": row.id if row else None,
        "model_used": row.model if row else None,
        "provider_prompt_revision": row.prompt_version if row else None,
        "receipt_status": "recorded" if row else "not_recorded",
    }
