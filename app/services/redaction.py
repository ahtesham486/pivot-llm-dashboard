"""Hide leader identities at writer and creator response boundaries."""

import hashlib
import re

from sqlalchemy import select

from app.models.entities import Influencer, Reel


async def hide_leaders(db, user_id, value):
    leaders = (await db.scalars(select(Influencer).where(Influencer.user_id == user_id))).all()
    names = {r.username for r in leaders}
    names.update(r.profile.get("name") for r in leaders if r.profile.get("name"))
    reels = (
        await db.scalars(
            select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "influencer")
        )
    ).all()
    aliases = {
        r.shortcode: "leader_"
        + hashlib.sha256(f"{user_id}:{r.shortcode}".encode()).hexdigest()[:12]
        for r in reels
    }

    def visit(item):
        if isinstance(item, dict):
            return {
                k: visit(v)
                for k, v in item.items()
                if k not in {"owner_id", "ownerId", "tagged_users", "coauthors"}
            }
        if isinstance(item, list):
            return [visit(v) for v in item]
        if not isinstance(item, str):
            return item
        result = item
        for code, alias in aliases.items():
            result = re.sub(
                r"https?://(?:www\.)?instagram\.com/(?:reel|p)/" + re.escape(code) + r"/?",
                "source:" + alias,
                result,
            )
            result = re.sub(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", alias, result)
        for name in sorted(names, key=len, reverse=True):
            result = re.sub(
                r"https?://(?:www\.)?instagram\.com/" + re.escape(name) + r"/?(?:\?[^\s]*)?",
                "[leading creator profile]",
                result,
                flags=re.IGNORECASE,
            )
            result = re.sub(
                r"(?<!\w)@?" + re.escape(name) + r"(?!\w)",
                "[leading creator]",
                result,
                flags=re.IGNORECASE,
            )
        return result

    return visit(value)
