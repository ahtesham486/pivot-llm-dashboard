"""Explicit live synthetic model probe: python -m scripts.smoke_llm --run-inference.

Sends no creator data. May consume provider tokens; no fallback or automatic retries.
Never logs keys, provider response bodies, or request headers.
"""

import argparse
import asyncio
import json

import httpx

from app.core.config import get_settings


async def probe():
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": "Bearer " + settings.openrouter_api_key.get_secret_value()
                },
                json={
                    "model": settings.model_analysis,
                    "messages": [
                        {
                            "role": "user",
                            "content": 'Synthetic connectivity test only. Return exactly the JSON object {"status":"ok"}.',
                        }
                    ],
                    "max_tokens": 128,
                    "response_format": {"type": "json_object"},
                    "reasoning": {"enabled": False},
                },
            )
        if not response.is_success:
            print(f"Configured model: HTTP {response.status_code}; inference not verified")
            return 1
        payload = response.json()
        value = json.loads(payload["choices"][0]["message"]["content"])
        valid = value == {"status": "ok"}
        print(f"Configured model: HTTP 200; synthetic JSON valid={valid}")
        return 0 if valid else 1
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        print("Configured model: response unavailable or invalid; inference not verified")
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-inference", action="store_true", required=True)
    parser.parse_args()
    raise SystemExit(asyncio.run(probe()))
