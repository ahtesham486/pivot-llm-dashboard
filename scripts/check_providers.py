"""Read-only credential checks. Never print provider response bodies or credentials."""

import asyncio

import httpx

from app.core.config import get_settings


async def main():
    settings = get_settings()
    async with httpx.AsyncClient(timeout=30) as client:
        checks = [
            (
                "OpenRouter",
                "https://openrouter.ai/api/v1/key",
                settings.openrouter_api_key.get_secret_value(),
            ),
            ("Apify", "https://api.apify.com/v2/users/me", settings.apify_token.get_secret_value()),
        ]
        for label, url, credential in checks:
            try:
                response = await client.get(url, headers={"Authorization": f"Bearer {credential}"})
                print(
                    f"{label}: HTTP {response.status_code} ({'accepted' if response.is_success else 'not accepted'})"
                )
            except httpx.HTTPError:
                print(f"{label}: connection unavailable")


if __name__ == "__main__":
    asyncio.run(main())
