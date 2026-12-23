"""Bounded HTTPS image downloads from authenticated-provider Meta CDN URLs only."""

import asyncio
import ipaddress
import socket
from io import BytesIO
from urllib.parse import urlsplit

import httpx

from app.core.errors import AppError


async def _fetch_native(url, client=None, resolver=None, *, video=False):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise AppError("UNTRUSTED_MEDIA_HOST", "Invalid native media URL", 422) from None
    host = (parsed.hostname or "").lower()
    domains = {"cdninstagram.com", "fbcdn.net"}
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port not in {None, 443}
        or not any(host == d or host.endswith("." + d) for d in domains)
    ):
        raise AppError("UNTRUSTED_MEDIA_HOST", "Only native Meta CDN image URLs are allowed", 422)
    resolve = resolver or asyncio.get_running_loop().getaddrinfo
    addresses = await resolve(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise AppError("UNTRUSTED_MEDIA_ADDRESS", "Media address is not a public CDN address", 422)
    owned_client = client is None
    session = client or httpx.AsyncClient(
        timeout=httpx.Timeout(30, connect=10), follow_redirects=False, trust_env=False
    )
    try:
        async with session.stream(
            "GET",
            url,
            follow_redirects=False,
            headers={"Accept": "video/mp4,video/quicktime" if video else "image/jpeg,image/png"},
        ) as response:
            if response.status_code in {401, 403, 404, 410}:
                raise AppError(
                    "MEDIA_URL_UNAVAILABLE",
                    "Native media URL expired or is inaccessible; refresh it or upload the asset",
                    409,
                )
            if response.status_code != 200:
                raise AppError(
                    "MEDIA_DOWNLOAD_FAILED", "Native media image could not be downloaded", 502
                )
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            if mime not in (
                {"video/mp4", "video/quicktime"} if video else {"image/jpeg", "image/png"}
            ):
                raise AppError(
                    "UNSUPPORTED_IMAGE", "Native asset is not an available JPEG/PNG image", 415
                )
            data = BytesIO()
            async for chunk in response.aiter_bytes():
                if data.tell() + len(chunk) > (100 if video else 12) * 1024 * 1024:
                    raise AppError(
                        "IMAGE_TOO_LARGE", "Native image exceeds the 12 MiB download bound", 413
                    )
                data.write(chunk)
            data.seek(0)
            return data, mime
    finally:
        if owned_client:
            await session.aclose()


async def fetch_meta_image(url, client=None, resolver=None):
    return await _fetch_native(url, client, resolver)


async def fetch_meta_video(url, client=None, resolver=None):
    return await _fetch_native(url, client, resolver, video=True)
