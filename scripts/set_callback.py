"""Pick the active callback-only tunnel hostname and write it into .env."""

import argparse
import re
from pathlib import Path

from dotenv import set_key

# Cloudflare only for local OAuth. Never accept api.trycloudflare.com or Pinggy.
SOURCES = [
    (
        Path(".local/cloudflared.stderr.log"),
        re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com\b"),
        "trycloudflare",
    ),
    (
        Path(".local/cloudflared.stdout.log"),
        re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com\b"),
        "trycloudflare",
    ),
]


def _origins(log_path: Path, pattern: re.Pattern[str], kind: str) -> list[str]:
    if not log_path.exists():
        return []
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    found: list[str] = []
    for match in pattern.finditer(text):
        host = match.group(1)
        if kind == "trycloudflare" and host == "api":
            continue
        found.append(match.group(0))
    return found


parser = argparse.ArgumentParser()
parser.add_argument("--provider", choices=["auto", "cloudflare"], default="cloudflare")
provider = parser.parse_args().provider
origin = None
for log_path, pattern, kind in SOURCES:
    if provider in {"cloudflare", "auto"} and kind != "trycloudflare":
        continue
    matches = _origins(log_path, pattern, kind)
    if matches:
        origin = matches[-1]
        break

if not origin:
    raise SystemExit("No Cloudflare tunnel hostname found. Check .local/cloudflared.*.log")

callback = origin + "/api/v1/instagram/callback"
set_key(".env", "PUBLIC_API_URL", origin)
set_key(".env", "META_REDIRECT_URI", callback)
Path(".local/callback-url.txt").write_text(callback + "\n", encoding="utf-8")
print("Meta OAuth redirect URI: " + callback)
