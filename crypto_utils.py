"""
crypto_utils.py — encrypts/decrypts the Gmail App Password before it's
stored in the database, using a key that lives only in .env (never in the
database itself). Losing the .env key means old encrypted passwords can't
be read back — just re-enter the app password in Admin > Mail Alerts if
that ever happens.
"""

import os

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

load_dotenv()

_KEY = os.getenv("APP_SECRET_KEY")


class SecretKeyMissing(Exception):
    pass


def _fernet():
    if not _KEY:
        raise SecretKeyMissing(
            "APP_SECRET_KEY is not set in .env. Generate one with:\n"
            "  python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"\n"
            "then add it to .env as APP_SECRET_KEY=<the generated value>."
        )
    return Fernet(_KEY.encode() if isinstance(_KEY, str) else _KEY)


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise ValueError(
            "Could not decrypt the stored app password — the APP_SECRET_KEY "
            "in .env doesn't match the key it was saved with. Re-enter the "
            "app password in Admin > Mail Alerts."
        )


def key_configured() -> bool:
    return bool(_KEY)
