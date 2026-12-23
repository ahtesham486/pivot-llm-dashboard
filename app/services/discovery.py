"""Metadata-only discovery with overlap; never reruns transcription or model analysis."""

from datetime import datetime

from app.core.errors import AppError
from app.services.engine_policy import aware


def post_time(post):
    try:
        return aware(datetime.fromisoformat(post["timestamp"].replace("Z", "+00:00")))
    except (ValueError, KeyError, TypeError):
        raise AppError(
            "MEDIA_TIMESTAMP_INVALID", "Discovery needs valid provider publication timestamps", 502
        ) from None


class DiscoveryService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    async def discover(self, *, force=False, redis=None):
        from app.services.ingestion import IngestionService

        result = await IngestionService(self.db, self.user_id, redis).synchronize("discover", force)
        return {
            **result["data"],
            "cached": result["data"].get("cached", False),
            "model_calls": 0,
            "transcription_calls": 0,
        }
