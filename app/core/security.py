from datetime import timedelta

import jwt
from argon2 import PasswordHasher
from cryptography.fernet import Fernet

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import now, uid

passwords = PasswordHasher()


def token(subject: str, kind: str, seconds: int, jti: str | None = None):
    return jwt.encode(
        {
            "sub": subject,
            "type": kind,
            "exp": now() + timedelta(seconds=seconds),
            "iat": now(),
            "jti": jti or uid(),
            "iss": "creator-audit",
        },
        get_settings().app_secret_key.get_secret_value(),
        algorithm="HS256",
    )


def decode(value: str, kind: str):
    try:
        claims = jwt.decode(
            value,
            get_settings().app_secret_key.get_secret_value(),
            algorithms=["HS256"],
            issuer="creator-audit",
            options={"require": ["sub", "exp", "iat", "jti", "type"]},
        )
        if claims["type"] != kind:
            raise ValueError()
        return claims
    except (jwt.PyJWTError, ValueError):
        raise AppError("INVALID_TOKEN", "Token is invalid or expired", 401) from None


def cipher():
    key = get_settings().fernet_key.get_secret_value()
    if not key:
        raise AppError("CONFIGURATION_ERROR", "Instagram token encryption is not configured", 503)
    return Fernet(key.encode())
