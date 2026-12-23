import socket
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import MediaUpload, Outcome, Publication
from app.models.entities import InstagramAccount, User, now
from app.schemas.vision import ImageFacts, SequenceFacts
from app.services.instagram import InstagramService, purge_instagram
from app.services.media_fetch import fetch_meta_image
from app.services.native_visual import review_native
from app.services.uploads import upload_path
from tests.conftest import register
from tests.test_vision import picture


async def test_children_pagination_keeps_provider_order_and_never_follows_next_url(
    harness, monkeypatch
):
    client, factory, _ = harness
    await register(client)
    request = AsyncMock(
        side_effect=[
            {"id": "123456789", "media_type": "CAROUSEL_ALBUM"},
            {
                "data": [{"id": "333333", "media_type": "IMAGE"}],
                "paging": {"next": "http://127.0.0.1/private", "cursors": {"after": "cursor-safe"}},
            },
            {"data": [{"id": "111111", "media_type": "IMAGE"}]},
        ]
    )
    service = InstagramService()
    service.request = request
    async with factory() as db:
        account = await db.scalar(select(InstagramAccount))
        result = await service.media_assets(account, "123456789")
    assert result["complete"] and [row["id"] for row in result["assets"]] == ["333333", "111111"]
    assert all(
        call.args[1].startswith("https://graph.instagram.com/") for call in request.call_args_list
    )
    assert request.call_args_list[2].kwargs["params"]["after"] == "cursor-safe"


@pytest.mark.parametrize(
    "url",
    [
        "http://scontent.cdninstagram.com/x",
        "https://127.0.0.1/x",
        "https://scontent.cdninstagram.com.evil.test/x",
        "https://scontent.cdninstagram.com:bad/x",
    ],
)
async def test_native_image_fetch_rejects_untrusted_urls_before_network(url):
    resolve = AsyncMock()
    with pytest.raises(AppError):
        await fetch_meta_image(url, resolver=resolve)
    assert resolve.await_count == 0


async def test_native_image_fetch_rejects_private_dns_and_redirects():
    url = "https://scontent.cdninstagram.com/image.jpg"
    private = AsyncMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    )
    with pytest.raises(AppError, match="public CDN"):
        await fetch_meta_image(url, resolver=private)
    public = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))])
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(AppError, match="could not be downloaded"):
            await fetch_meta_image(url, client=client, resolver=public)
    assert len(calls) == 1


async def test_native_mixed_carousel_preserves_missing_positions_and_purges_only_meta_files(
    harness, monkeypatch, tmp_path
):
    client, factory, _ = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await register(client)
    manifest = {
        "parent_id": "123456789",
        "complete": True,
        "order_basis": "provider_children_response_order",
        "assets": [
            {
                "position": 1,
                "id": "111111",
                "media_type": "IMAGE",
                "media_url": "https://scontent.cdninstagram.com/a.jpg",
            },
            {
                "position": 2,
                "id": "222222",
                "media_type": "VIDEO",
                "media_url": "https://scontent.cdninstagram.com/b.mp4",
            },
            {
                "position": 3,
                "id": "333333",
                "media_type": "IMAGE",
                "media_url": "https://scontent.cdninstagram.com/c.jpg",
            },
        ],
    }
    monkeypatch.setattr(
        "app.services.instagram.InstagramService.media_assets", AsyncMock(return_value=manifest)
    )

    async def fetch(url):
        return BytesIO(picture("white" if "a.jpg" in url else "yellow", "Fixture")), "image/jpeg"

    monkeypatch.setattr("app.services.native_visual.fetch_meta_image", fetch)

    async def generate(self, task, data, schema, memory=None, images=None):
        if task == "image_facts":
            return ImageFacts(
                asset_key=data["asset_key"],
                media_kind="poster",
                visible_text=[],
                focal_position="center",
                text_density="low",
                contrast="high",
                hierarchy=[],
                visible_subjects=[],
                inferred_purpose="unknown",
                observations=[],
                limitations=[],
            )
        assert data["missing_positions"] == [2]
        return SequenceFacts(
            frames=[
                {
                    "position": a["position"],
                    "asset_key": a["asset_key"],
                    "role": "unknown",
                    "contribution": "visible image",
                }
                for a in data["assets"]
            ],
            narrative_flow="Partial",
            missing_context=["Video at position 2"],
            limitations=[],
        )

    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        pub = Publication(
            user_id=user.id,
            platform_post_id="123456789",
            published_at=now(),
            verified=True,
            baseline={},
            data={"account_id": account.id, "provider_user_id": account.ig_user_id},
        )
        db.add(pub)
        await db.commit()
        result = await review_native(db, user.id, None, pub.id)
        await db.commit()
        assert result["status"] == "incomplete_sequence"
        assert [row["position"] for row in result["assets"]] == [1, 3]
        assert [row["position"] for row in result["sequence"]["frames"]] == [1, 3]
        assert result["unavailable"][0]["position"] == 2
        files = [
            upload_path(row.storage_key) for row in (await db.scalars(select(MediaUpload))).all()
        ]
        assert len(files) == 2 and all(path.exists() for path in files)
        creator_file = upload_path("creator-owned.txt")
        creator_file.write_bytes(b"own")
        db.add(
            MediaUpload(
                user_id=user.id,
                storage_key="creator-owned.txt",
                mime_type="text/plain",
                size_bytes=3,
                fingerprint="a" * 64,
                expires_at=now() + timedelta(days=30),
                data={"acquisition": "creator_upload"},
            )
        )
        await db.commit()
        await purge_instagram(db, user.id)
        assert not (await db.scalars(select(Publication))).all()
        assert not (await db.scalars(select(Outcome))).all()
        assert not any(path.exists() for path in files)
        assert creator_file.read_bytes() == b"own"
        assert len((await db.scalars(select(MediaUpload))).all()) == 1
