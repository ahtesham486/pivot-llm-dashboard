import asyncio
import base64
import hashlib
import hmac
import json
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import cipher, decode, token
from app.models.entities import (
    AuditRun,
    ContentIdea,
    IdeaFeedback,
    Influencer,
    InstagramAccount,
    LLMCall,
    PerformanceSnapshot,
    ProfileSnapshot,
    Reel,
    ScrapeCache,
    User,
    UserMemory,
    UserSummary,
    now,
    uid,
)


class InstagramService:
    def __init__(self, client=None):
        self.settings = get_settings()
        self.client = client

    async def request(self, method, url, **kwargs):
        # Retry safe reads only. OAuth exchanges and publishing writes are never
        # repeated after an ambiguous network failure.
        attempts = 3 if method.upper() == "GET" else 1
        for attempt in range(attempts):
            try:
                if self.client is not None:
                    # Injected client owns its transport/pool; do not build
                    # (and immediately discard) a default client per request.
                    response = await self.client.request(method, url, **kwargs)
                else:
                    async with httpx.AsyncClient(timeout=30) as client:
                        response = await client.request(method, url, **kwargs)
                if response.status_code in {429, 500, 502, 503, 504}:
                    if attempt + 1 < attempts:
                        await asyncio.sleep(2**attempt)
                        continue
                    raise AppError(
                        "INSTAGRAM_UNAVAILABLE",
                        "Instagram temporarily unavailable; retry later",
                        503,
                    )
                data = response.json()
                error = data.get("error") if isinstance(data, dict) else None
                if error and error.get("code") == 190:
                    raise AppError(
                        "IG_RECONNECT_REQUIRED",
                        "Instagram authorization expired or was revoked",
                        401,
                    )
                if response.status_code == 403 or (error and error.get("code") in {10, 200}):
                    raise AppError(
                        "IG_PERMISSION_REQUIRED",
                        "The requested Instagram capability needs granted permission",
                        403,
                    )
                if response.status_code >= 400 or error or not isinstance(data, dict):
                    raise AppError(
                        "INSTAGRAM_REQUEST_REJECTED",
                        "Instagram rejected the requested fields or operation",
                        502,
                    )
                return data
            except httpx.TransportError:
                if attempt + 1 < attempts:
                    await asyncio.sleep(2**attempt)
                    continue
                raise AppError(
                    "INSTAGRAM_UNAVAILABLE",
                    "Instagram connection failed; existing authorization was not changed",
                    503,
                ) from None
            except ValueError:
                raise AppError(
                    "INSTAGRAM_INVALID_RESPONSE", "Instagram returned an invalid response", 502
                ) from None
        raise AppError("INSTAGRAM_UNAVAILABLE", "Instagram temporarily unavailable", 503)

    def _authorize(self, subject, redis):
        if not self.settings.meta_app_id:
            raise AppError("CONFIGURATION_ERROR", "META_APP_ID is not configured", 503)
        state = token(subject, "oauth", 600)
        claims = decode(state, "oauth")
        # store as str; fakeredis/redis may return bytes
        return_coro = redis.set(f"oauth:{claims['jti']}", subject, ex=600)
        return state, return_coro

    async def authorization_url(self, user_id, redis, frontend_origin: str | None = None):
        state, store = self._authorize(user_id, redis)
        await store
        await self._store_frontend_origin(state, redis, frontend_origin)
        return self._authorize_link(state)

    async def start_login(self, redis, username: str, frontend_origin: str | None = None):
        session_id = uid()
        state, store = self._authorize(session_id, redis)
        await store
        await redis.set(f"oauth_session:{session_id}", username.lower(), ex=600)
        await self._store_frontend_origin(state, redis, frontend_origin)
        return session_id, self._authorize_link(state)

    async def _store_frontend_origin(self, state, redis, frontend_origin: str | None):
        if not frontend_origin:
            return
        claims = decode(state, "oauth")
        await redis.set(f"oauth_frontend:{claims['jti']}", frontend_origin.rstrip("/"), ex=600)

    async def pop_frontend_origin(self, state, redis) -> str | None:
        if not state:
            return None
        try:
            claims = decode(state, "oauth")
        except Exception:
            return None
        value = await redis.getdel(f"oauth_frontend:{claims['jti']}")
        if isinstance(value, bytes):
            value = value.decode()
        return value

    def _authorize_link(self, state):
        scopes = ["instagram_business_basic"]
        for enabled, permission in (
            (self.settings.meta_messages_enabled, "instagram_business_manage_messages"),
            (self.settings.meta_comments_enabled, "instagram_business_manage_comments"),
            (self.settings.meta_publish_enabled, "instagram_business_content_publish"),
            (self.settings.meta_insights_enabled, "instagram_business_manage_insights"),
        ):
            if enabled:
                scopes.append(permission)
        return "https://www.instagram.com/oauth/authorize?" + urlencode(
            {
                "force_reauth": str(self.settings.meta_force_reauth).lower(),
                "client_id": self.settings.meta_app_id,
                "redirect_uri": self.settings.meta_redirect_uri,
                "scope": ",".join(scopes),
                "response_type": "code",
                "state": state,
            }
        )

    async def consume_state(self, state, redis):
        claims = decode(state, "oauth")
        stored = await redis.getdel(f"oauth:{claims['jti']}")
        if isinstance(stored, bytes):
            stored = stored.decode()
        if stored != claims["sub"]:
            raise AppError(
                "INVALID_STATE",
                "OAuth state is expired or already used. Run Postman Connect again and open the NEW authorization_url (do not reuse Meta Embed URL).",
                400,
            )
        return claims["sub"]

    async def pop_login_username(self, session_id, redis):
        value = await redis.getdel(f"oauth_session:{session_id}")
        if isinstance(value, bytes):
            value = value.decode()
        return value

    async def exchange(self, code):
        short = await self.request(
            "POST",
            "https://api.instagram.com/oauth/access_token",
            data={
                "client_id": self.settings.meta_app_id,
                "client_secret": self.settings.meta_app_secret.get_secret_value(),
                "grant_type": "authorization_code",
                "redirect_uri": self.settings.meta_redirect_uri,
                "code": code,
            },
        )
        return await self.request(
            "GET",
            "https://graph.instagram.com/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self.settings.meta_app_secret.get_secret_value(),
                "access_token": short["access_token"],
            },
        )

    async def profile(self, access_token):
        data = await self.request(
            "GET",
            "https://graph.instagram.com/me",
            params={
                "fields": "user_id,username,name,account_type,profile_picture_url,followers_count,follows_count,media_count,biography",
            },
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if data.get("account_type", "").upper() not in {"BUSINESS", "MEDIA_CREATOR", "CREATOR"}:
            raise AppError(
                "IG_ACCOUNT_NOT_PROFESSIONAL",
                "Connect a Business or Creator Instagram account",
                422,
            )
        data.pop("profile_picture_url", None)
        return data

    def _store_account(self, account, profile, access_token, expires_in, *, rotate_connection=True):
        account.ig_user_id = str(profile["user_id"])
        account.username = profile["username"]
        account.account_type = profile["account_type"]
        account.encrypted_token = cipher().encrypt(access_token.encode()).decode()
        account.expires_at = now() + timedelta(seconds=expires_in)
        account.last_sync = now()
        previous = account.profile if isinstance(account.profile, dict) else {}
        revision = previous.get("_connection_revision") if not rotate_connection else None
        account.profile = {
            **profile,
            "_connection_revision": revision or uid(),
            "_observed_at": now().isoformat(),
        }

    async def _claim_instagram_username(self, db, user, handle: str):
        taken = await db.scalar(select(User).where(User.username == handle, User.id != user.id))
        if taken:
            taken.username = f"released_{taken.id[:8]}"
            await db.flush()
        user.username = handle

    async def connect(self, db, user_id, code) -> tuple[User, str]:
        """Link Instagram to the signed-in Pivot user.

        Returns (user, sync_mode) where sync_mode is:
        - skip: same user reconnected the same IG — refresh tokens only, no scrape
        - bootstrap: first link or IG transferred from another Pivot user — full ingest
        """
        from app.models.engine import AccountSync

        result = await self.exchange(code)
        profile = await self.profile(result["access_token"])
        ig_user_id = str(profile["user_id"])
        by_ig = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.ig_user_id == ig_user_id)
        )
        by_user = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        )
        user = await db.get(User, user_id)
        if user is None:
            raise AppError("USER_NOT_FOUND", "User no longer exists", 404)

        sync_mode = "bootstrap"
        if by_ig and by_ig.user_id != user_id:
            # New Pivot user takes this Instagram. Keep the signed-in session;
            # do not open the previous owner's dashboard. Reset sync so scrape
            # + analysis run fresh for this user.
            if by_user and by_user.id != by_ig.id:
                await db.delete(by_user)
                await db.flush()
            previous_owner_id = by_ig.user_id
            by_ig.user_id = user_id
            account = by_ig
            self._store_account(
                account,
                profile,
                result["access_token"],
                result.get("expires_in", 5184000),
                rotate_connection=True,
            )
            sync = await db.scalar(
                select(AccountSync).where(
                    AccountSync.account_id == account.id,
                    AccountSync.provider_user_id == ig_user_id,
                )
            )
            if sync:
                sync.user_id = user_id
                sync.data = {
                    "connection_status": "pending_sync",
                    "transferred_from": previous_owner_id,
                }
            # Reassign prior ingested media + evidence to the new owner so
            # bootstrap does not UniqueViolation on posts/evidence keys.
            from app.models.engine import IngestedPost, SourceEvidence

            prior_posts = (
                await db.scalars(
                    select(IngestedPost).where(
                        IngestedPost.account_id == account.id,
                        IngestedPost.provider_user_id == ig_user_id,
                    )
                )
            ).all()
            media_ids = []
            for post in prior_posts:
                post.user_id = user_id
                data = dict(post.data or {})
                data["analysis_state"] = "pending"
                data["caption_analysis_stale"] = True
                data["admission"] = "full_analysis"
                data.pop("analysis_result", None)
                post.data = data
                media_ids.append(post.media_id)
            if media_ids:
                evid_rows = (
                    await db.scalars(
                        select(SourceEvidence).where(
                            SourceEvidence.platform == "instagram",
                            SourceEvidence.lane == "own",
                            SourceEvidence.external_id.in_(media_ids),
                        )
                    )
                ).all()
                by_external: dict[str, list] = {}
                for row in evid_rows:
                    by_external.setdefault(row.external_id, []).append(row)
                for group in by_external.values():
                    keep = next((row for row in group if row.user_id == user_id), group[0])
                    keep.user_id = user_id
                    for row in group:
                        if row.id != keep.id:
                            await db.delete(row)
            await self._claim_instagram_username(db, user, profile["username"])
            await db.commit()
            return user, "bootstrap"

        if by_user:
            same_ig = by_user.ig_user_id == ig_user_id
            account = by_user
            self._store_account(
                account,
                profile,
                result["access_token"],
                result.get("expires_in", 5184000),
                rotate_connection=not same_ig,
            )
            sync_mode = "skip" if same_ig else "bootstrap"
        else:
            account = InstagramAccount(user_id=user_id)
            db.add(account)
            self._store_account(
                account,
                profile,
                result["access_token"],
                result.get("expires_in", 5184000),
                rotate_connection=True,
            )
            sync_mode = "bootstrap"

        await self._claim_instagram_username(db, user, profile["username"])
        await db.commit()
        return user, sync_mode

    async def login_or_register(self, db, code, claimed_username: str | None = None):
        result = await self.exchange(code)
        profile = await self.profile(result["access_token"])
        ig_username = profile["username"]
        if claimed_username and claimed_username.lower() != ig_username.lower():
            raise AppError(
                "USERNAME_MISMATCH",
                f"Instagram account @{ig_username} does not match @{claimed_username}",
                422,
            )
        ig_user_id = str(profile["user_id"])
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.ig_user_id == ig_user_id)
        )
        if account:
            user = await db.get(User, account.user_id)
            if user is None:
                raise AppError("USER_NOT_FOUND", "User no longer exists", 404)
            user.username = ig_username
        else:
            taken = await db.scalar(select(User).where(User.username == ig_username))
            if taken:
                raise AppError(
                    "USERNAME_TAKEN",
                    "This Instagram username is already linked to another account",
                    409,
                )
            user = User(username=ig_username)
            db.add(user)
            await db.flush()
            account = InstagramAccount(user_id=user.id)
            db.add(account)
        self._store_account(
            account, profile, result["access_token"], result.get("expires_in", 5184000)
        )
        await db.commit()
        return user

    async def refresh(self, account):
        result = await self.request(
            "GET",
            "https://graph.instagram.com/refresh_access_token",
            params={
                "grant_type": "ig_refresh_token",
                "access_token": cipher().decrypt(account.encrypted_token.encode()).decode(),
            },
        )
        account.encrypted_token = cipher().encrypt(result["access_token"].encode()).decode()
        account.expires_at = now() + timedelta(seconds=result.get("expires_in", 5184000))
        account.last_sync = now()

    async def media(self, account, limit=50):
        """Owner metadata pagination; never follow a provider-supplied URL."""
        token_value = cipher().decrypt(account.encrypted_token.encode()).decode()
        result: list[dict] = []
        after = None
        for _ in range(10):
            params = {
                "fields": "id,caption,media_type,media_product_type,timestamp,permalink,like_count,comments_count",
                "limit": min(100, limit - len(result)),
            }
            if after:
                params["after"] = after
            page = await self.request(
                "GET",
                f"https://graph.instagram.com/{account.ig_user_id}/media",
                params=params,
                headers={"Authorization": f"Bearer {token_value}"},
            )
            result.extend(page.get("data", []))
            after = page.get("paging", {}).get("cursors", {}).get("after")
            if len(result) >= limit or not after or not page.get("paging", {}).get("next"):
                break
        return result[:limit]

    async def media_assets(self, account, media_id, limit=20):
        if not str(media_id).isdigit() or not 1 <= limit <= 20:
            raise AppError(
                "INVALID_MEDIA_ID", "Use a native media ID and a bounded asset count", 422
            )
        value = cipher().decrypt(account.encrypted_token.encode()).decode()
        headers = {"Authorization": f"Bearer {value}"}
        parent = await self.request(
            "GET",
            f"https://graph.instagram.com/{media_id}",
            params={"fields": "id,media_type,media_url"},
            headers=headers,
        )
        if str(parent.get("id")) != str(media_id):
            raise AppError(
                "MEDIA_SOURCE_MISMATCH", "Provider returned a different parent media ID", 502
            )
        if parent.get("media_type") != "CAROUSEL_ALBUM":
            return {
                "parent_id": str(media_id),
                "assets": [{**parent, "position": 1}],
                "complete": True,
                "order_basis": "single_provider_media",
            }
        assets: list[dict] = []
        after = None
        complete = False
        for _ in range(20):
            params = {"fields": "id,media_type,media_url", "limit": limit - len(assets)}
            if after:
                params["after"] = after
            page = await self.request(
                "GET",
                f"https://graph.instagram.com/{media_id}/children",
                params=params,
                headers=headers,
            )
            values = page.get("data", [])
            if not isinstance(values, list):
                raise AppError(
                    "INVALID_MEDIA_RESPONSE", "Provider children listing is invalid", 502
                )
            for child in values:
                if not isinstance(child, dict) or not child.get("id"):
                    raise AppError(
                        "INVALID_MEDIA_RESPONSE", "A carousel child has no valid identity", 502
                    )
                if any(str(previous.get("id")) == str(child.get("id")) for previous in assets):
                    raise AppError(
                        "DUPLICATE_MEDIA_CHILD", "Provider repeated a carousel child", 502
                    )
                assets.append({**child, "position": len(assets) + 1})
            paging = page.get("paging", {})
            if not paging.get("next"):
                complete = True
                break
            after = paging.get("cursors", {}).get("after")
            if not after or len(assets) >= limit or not values:
                break
        return {
            "parent_id": str(media_id),
            "assets": assets[:limit],
            "complete": complete and 0 < len(assets) <= limit,
            "order_basis": "provider_children_response_order",
        }

    async def media_metrics(self, account, media_id):
        if not str(media_id).isdigit():
            raise AppError("INVALID_MEDIA_ID", "Use a native Instagram media ID", 422)
        value = cipher().decrypt(account.encrypted_token.encode()).decode()
        result = await self.request(
            "GET",
            f"https://graph.instagram.com/{media_id}",
            params={"fields": "id,like_count,comments_count,caption"},
            headers={"Authorization": f"Bearer {value}"},
        )
        if str(result.get("id")) != str(media_id):
            raise AppError("METRIC_SOURCE_MISMATCH", "Provider returned a different media ID", 502)
        return result

    def signed_request(self, signed):
        secret = self.settings.meta_app_secret.get_secret_value()
        if not secret:
            raise AppError("CONFIGURATION_ERROR", "Meta callbacks are not configured", 503)
        try:
            signature, payload = signed.split(".", 1)
            decoded = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
            expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(decoded, expected):
                raise ValueError()
            data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if data.get("algorithm", "").upper() != "HMAC-SHA256" or not data.get("user_id"):
                raise ValueError()
            return str(data["user_id"])
        except (ValueError, KeyError, TypeError):
            raise AppError("INVALID_SIGNATURE", "Invalid Meta signed request", 400) from None


async def purge_instagram(db, user_id):
    from app.models.engine import (
        AudienceRequest,
        Capability,
        CommentRecord,
        ContentPlan,
        DraftReview,
        EngineEvent,
        EngineRequest,
        IssuedReport,
        MediaUpload,
        Outcome,
        Publication,
        SourceEvidence,
    )
    from app.services.foundation_controls import revoke_contributions
    from app.services.privacy import drain_asset_cleanup, queue_asset_cleanup

    await revoke_contributions(db, user_id)
    native_uploads = (
        await db.scalars(
            select(MediaUpload).where(
                MediaUpload.user_id == user_id,
                MediaUpload.data["acquisition"].as_string() == "meta_owned_media",
            )
        )
    ).all()
    await queue_asset_cleanup(db, native_uploads)
    for upload in native_uploads:
        await db.delete(upload)

    for derived_model in (
        AudienceRequest,
        CommentRecord,
        SourceEvidence,
        DraftReview,
        Capability,
        IssuedReport,
        Outcome,
        Publication,
        EngineRequest,
        ContentPlan,
    ):
        await db.execute(delete(derived_model).where(derived_model.user_id == user_id))
    await db.execute(
        delete(EngineEvent).where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind.not_in(
                ["consent_decision", "provider_benchmark", "operational_usage"]
            ),
        )
    )
    # Derived analyses and memory may contain Instagram personal data too.
    for model in (
        IdeaFeedback,
        ContentIdea,
        PerformanceSnapshot,
        LLMCall,
        AuditRun,
        ProfileSnapshot,
        Reel,
        Influencer,
        ScrapeCache,
        UserMemory,
        UserSummary,
        InstagramAccount,
    ):
        await db.execute(delete(model).where(model.user_id == user_id))
    await db.commit()
    await drain_asset_cleanup(db)
