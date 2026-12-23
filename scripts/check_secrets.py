"""Check Git-visible files for real configured secrets without printing secret values."""

import re
import subprocess
from pathlib import Path

from dotenv import dotenv_values

values = dotenv_values(".env")
names = ("APP_SECRET_KEY", "FERNET_KEY", "META_APP_SECRET", "APIFY_TOKEN", "OPENROUTER_API_KEY")
secrets = [values[name] for name in names if values.get(name) and len(values[name]) > 12]
files = (
    subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    .decode()
    .split("\0")
)
failures = []
for filename in files:
    if not filename or not Path(filename).is_file():
        continue
    content = Path(filename).read_text(encoding="utf-8", errors="ignore")
    if any(value in content for value in secrets) or re.search(r"sk-or-v1-[a-f0-9]{64}", content):
        failures.append(filename)
if failures:
    raise SystemExit("Possible secret in: " + ", ".join(failures))
print("No configured credentials or OpenRouter key patterns found in Git-visible files.")
