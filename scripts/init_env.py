"""Generate local encryption/signing keys without printing secrets or overwriting .env."""

import secrets
from pathlib import Path

from cryptography.fernet import Fernet

target = Path(".env")
if target.exists():
    raise SystemExit(".env already exists; kept unchanged")
text = Path(".env.example").read_text(encoding="utf-8")
text = text.replace("APP_SECRET_KEY=", "APP_SECRET_KEY=" + secrets.token_urlsafe(48), 1)
text = text.replace("FERNET_KEY=", "FERNET_KEY=" + Fernet.generate_key().decode(), 1)
with target.open("x", encoding="utf-8") as output:
    output.write(text)
print("Created ignored .env with random keys. Fill Meta, Apify and OpenRouter credentials.")
