"""Configure the canonical local return origin without printing credentials."""

from dotenv import set_key

if __name__ == "__main__":
    set_key(".env", "FRONTEND_URL", "http://127.0.0.1:3000")
    set_key(".env", "ALLOW_CODE_ONLY_OAUTH", "false")
    print("Frontend return/CORS origin: http://127.0.0.1:3000")
