from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.api.deps import owned
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import cipher
from app.models.engine import Capability, EngineEvent, IdeaState, IdeaVersion, PublishingJob
from app.models.entities import InstagramAccount, now
from app.schemas.engine import PublicationInput
from app.services.engine_policy import aware, fingerprint
from app.services.entitlements import require_feature
from app.services.outcomes import OutcomeService
from app.services.versions import VersionService


class PublishingService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id
        self.settings = get_settings()

    async def create(self, idea_id, body):
        await require_feature(self.db, self.user_id, "creator")
        _, state = await VersionService(self.db, self.user_id).state(idea_id)
        if state.metadata_json.get("target") == "trial_manual" and body.mode == "automatic":
            raise AppError(
                "TRIAL_MANUAL_ONLY",
                "Trial plans support manual export; they cannot be submitted as ordinary automatic Reels",
                409,
            )
        if body.version != state.current_version:
            raise AppError("APPROVAL_VERSION_CONFLICT", "Approve the current content version", 409)
        version = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.idea_id == idea_id,
                IdeaVersion.number == body.version,
                IdeaVersion.user_id == self.user_id,
            )
        )
        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        if not account or aware(account.expires_at) <= now():
            raise AppError("IG_DISCONNECTED", "Reconnect before scheduling publication", 409)
        if body.mode == "automatic":
            proof = await self.capability(state.format)
            if state.format == "carousel":
                limit = proof.data.get("max_items")
                if not limit or not 2 <= len(body.assets) <= limit:
                    raise AppError(
                        "CAROUSEL_CAPABILITY_LIMIT",
                        "Carousel child count exceeds the proven platform limit",
                        422,
                    )
            if not self.settings.meta_publish_enabled:
                raise AppError(
                    "PUBLISHING_DISABLED",
                    "Automatic publishing is not enabled; manual export is available",
                    409,
                )
            hosts = {
                h.strip().casefold()
                for h in self.settings.publishing_media_hosts.split(",")
                if h.strip()
            }
            for asset in body.assets:
                parsed = urlparse(asset.url)
                if (
                    parsed.scheme != "https"
                    or parsed.username
                    or parsed.password
                    or parsed.hostname not in hosts
                ):
                    raise AppError(
                        "MEDIA_ORIGIN_NOT_APPROVED",
                        "Publishing media must use a configured HTTPS storage origin",
                        422,
                    )
            if state.format in {"reel", "static"} and len(body.assets) != 1:
                raise AppError("ASSET_COUNT", "Reel/static posts require exactly one asset", 422)
            if state.format == "reel" and body.assets[0].kind != "video":
                raise AppError("ASSET_TYPE", "Reels require video", 422)
            if state.format == "static" and body.assets[0].kind != "image":
                raise AppError("ASSET_TYPE", "Static posts require an image", 422)
        snapshot = {
            "target": state.metadata_json.get("target", "regular"),
            "content": version.data,
            "assets": [a.model_dump() for a in body.assets],
            "account_id": account.id,
            "format": state.format,
            "mode": body.mode,
        }
        row = PublishingJob(
            user_id=self.user_id,
            idea_id=idea_id,
            account_id=account.id,
            version=body.version,
            approved_hash=fingerprint(snapshot),
            scheduled_at=body.scheduled_at,
            status="scheduled",
            data={
                "approved_snapshot": snapshot,
                "approved_at": now().isoformat(),
                "attempts": [],
                "container_ids": [],
                "publish_attempted": False,
            },
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def capability(self, fmt):
        proof = await self.db.scalar(
            select(Capability).where(
                Capability.user_id == self.user_id,
                Capability.platform == "instagram",
                Capability.name == f"publish_{fmt}",
                Capability.status == "proven",
            )
        )
        if not proof:
            raise AppError(
                "PUBLISHING_CAPABILITY_UNPROVEN",
                "Publishing account/format capability must be proven first",
                409,
            )
        return proof

    async def call(self, account, method, path, payload=None):
        token = cipher().decrypt(account.encrypted_token.encode()).decode()
        try:
            async with httpx.AsyncClient(timeout=45) as client:
                response = await client.request(
                    method,
                    "https://graph.instagram.com/" + path,
                    headers={"Authorization": f"Bearer {token}"},
                    data=payload if method == "POST" else None,
                    params=payload if method == "GET" else None,
                )
            response.raise_for_status()
            data = response.json()
            if data.get("error"):
                raise AppError("PUBLISH_REJECTED", "Platform rejected publication request", 502)
            return data
        except httpx.TransportError:
            raise AppError(
                "PUBLISH_UNCERTAIN", "Submission result is unknown; reconcile before retrying", 409
            ) from None
        except (httpx.HTTPStatusError, ValueError):
            raise AppError(
                "PUBLISH_REJECTED",
                "Platform request failed; inspect granted permissions and media requirements",
                502,
            ) from None

    async def process(self, job_id):
        row = await owned(self.db, PublishingJob, job_id, self.user_id)
        if row.status in {"published", "cancelled", "failed", "awaiting_manual", "held"}:
            return {"id": row.id, "status": row.status, "data": row.data}
        if aware(row.scheduled_at) > now():
            return {"id": row.id, "status": "scheduled"}
        await require_feature(self.db, self.user_id, "creator")
        snapshot = row.data["approved_snapshot"]
        current_state = await self.db.scalar(
            select(IdeaState).where(
                IdeaState.user_id == self.user_id, IdeaState.idea_id == row.idea_id
            )
        )
        if not current_state or current_state.current_version != row.version:
            row.status, row.data = "held", {**row.data, "error": "FRESH_APPROVAL_REQUIRED"}
            await self.db.commit()
            return {"id": row.id, "status": row.status, "error": "FRESH_APPROVAL_REQUIRED"}
        account = await self.db.get(InstagramAccount, row.account_id) if row.account_id else None
        if not account or aware(account.expires_at) <= now():
            row.status, row.data = "held", {**row.data, "error": "IG_DISCONNECTED"}
            await self.db.commit()
            return {"id": row.id, "status": row.status}
        if fingerprint(snapshot) != row.approved_hash:
            raise AppError("APPROVAL_CORRUPTED", "Approved instructions changed", 409)
        if snapshot["mode"] == "automatic" and (
            snapshot.get("target") == "trial_manual"
            or current_state.metadata_json.get("target") == "trial_manual"
        ):
            row.status, row.data = "held", {**row.data, "error": "TRIAL_MANUAL_ONLY"}
            await self.db.commit()
            return {"id": row.id, "status": row.status}
        if snapshot["mode"] == "manual":
            row.status = "awaiting_manual"
            self.db.add(
                EngineEvent(
                    user_id=self.user_id,
                    event_key=f"manual-publish:{row.id}",
                    kind="manual_publication_due",
                    subject_id=row.idea_id,
                    data={"publishing_job_id": row.id, "performance_evidence": False},
                )
            )
            await self.db.commit()
            return {"id": row.id, "status": row.status, "export": snapshot}
        await self.capability(snapshot["format"])
        if not self.settings.meta_publish_enabled:
            row.status, row.data = "held", {**row.data, "error": "PUBLISHING_DISABLED"}
            await self.db.commit()
            return {"id": row.id, "status": row.status}
        hosts = {
            h.strip().casefold()
            for h in self.settings.publishing_media_hosts.split(",")
            if h.strip()
        }
        for asset in snapshot["assets"]:
            parsed = urlparse(asset["url"])
            if (
                parsed.scheme != "https"
                or parsed.hostname not in hosts
                or parsed.username
                or parsed.password
            ):
                raise AppError(
                    "MEDIA_ORIGIN_NOT_APPROVED",
                    "Reapprove media using an allowed storage origin",
                    409,
                )
        try:
            if row.data.get("publish_attempted"):
                # Never re-submit media_publish after any ambiguous result.
                status = await self.call(
                    account, "GET", row.data["container_id"], {"fields": "status_code,status"}
                )
                row.status = "uncertain"
                attempts = row.data.get("reconciliation_attempts", 0) + 1
                row.status = "held" if attempts >= 3 else "uncertain"
                row.data = {
                    **row.data,
                    "reconciliation": status,
                    "reconciliation_attempts": attempts,
                    "action_required": "Resolve platform post ID from official account media before any resubmission",
                }
                await self.db.commit()
                return {"id": row.id, "status": row.status, "reconciliation": status}
            containers = list(row.data.get("container_ids", []))
            for asset in snapshot["assets"][len(containers) :]:
                payload = {"video_url" if asset["kind"] == "video" else "image_url": asset["url"]}
                if snapshot["format"] == "carousel":
                    payload["is_carousel_item"] = "true"
                    if asset["kind"] == "video":
                        payload["media_type"] = "VIDEO"
                else:
                    payload["caption"] = snapshot["content"].get("caption", "")
                    if snapshot["format"] == "reel":
                        payload["media_type"] = "REELS"
                result = await self.call(account, "POST", f"{account.ig_user_id}/media", payload)
                if not result.get("id"):
                    raise AppError("PUBLISH_INVALID_RESPONSE", "No container ID returned", 502)
                containers.append(str(result["id"]))
                row.data = {**row.data, "container_ids": containers}
                await self.db.commit()
            container = row.data.get("container_id")
            if not container:
                if snapshot["format"] == "carousel":
                    result = await self.call(
                        account,
                        "POST",
                        f"{account.ig_user_id}/media",
                        {
                            "media_type": "CAROUSEL",
                            "children": ",".join(containers),
                            "caption": snapshot["content"].get("caption", ""),
                        },
                    )
                    container = str(result["id"])
                else:
                    container = containers[0]
                row.data = {**row.data, "container_id": container}
                await self.db.commit()
            status = await self.call(account, "GET", container, {"fields": "status_code,status"})
            if status.get("status_code") != "FINISHED":
                checks = row.data.get("processing_checks", 0) + 1
                row.status = (
                    "failed" if status.get("status_code") in {"ERROR", "EXPIRED"} else "processing"
                )
                if checks >= 60:
                    row.status = "held"
                row.data = {**row.data, "container_status": status, "processing_checks": checks}
                await self.db.commit()
                return {"id": row.id, "status": row.status}
            row.data = {**row.data, "publish_attempted": True}
            row.status = "submitting"
            await self.db.commit()
            result = await self.call(
                account, "POST", f"{account.ig_user_id}/media_publish", {"creation_id": container}
            )
            post_id = result.get("id")
            if not post_id:
                raise AppError("PUBLISH_UNCERTAIN", "Publication returned no reliable post ID", 409)
            publication = await OutcomeService(self.db, self.user_id).register(
                PublicationInput(
                    platform_post_id=str(post_id),
                    idea_id=row.idea_id,
                    version=row.version,
                    origin="unknown",
                    published_at=now(),
                )
            )
            publication.verified = True
            publication.data = {
                **publication.data,
                "verification": "official_publish_response",
                "account_id": account.id,
                "publishing_job_id": row.id,
            }
            row.status, row.data = (
                "published",
                {
                    **row.data,
                    "platform_post_id": str(post_id),
                    "publication_id": publication.id,
                    "confirmed_at": now().isoformat(),
                },
            )
            await self.db.commit()
            return {
                "id": row.id,
                "status": "published",
                "platform_post_id": str(post_id),
                "publication_id": publication.id,
            }
        except AppError as exc:
            row.status = (
                "uncertain"
                if exc.code == "PUBLISH_UNCERTAIN" or row.data.get("publish_attempted")
                else "failed"
            )
            row.data = {**row.data, "error": exc.code}
            await self.db.commit()
            return {"id": row.id, "status": row.status, "error": exc.code}
