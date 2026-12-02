"""
Symmetric encryption for the Razer credentials we have to keep usable.

Razer has no API-key flow, so replaying a password through Playwright is the
only way to re-establish a session when cookies expire. That means the
password cannot be hashed -- it has to be recoverable. Encrypting it at rest
with a key held outside the database is the next best thing: a stolen
db.sqlite3 on its own is not enough to log in anywhere.

Set RAZER_ENCRYPTION_KEY in .env. Generate one with:

    python manage.py generate_key
"""

import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)

# Marks a value as produced by this module, so we can tell encrypted blobs
# apart from legacy plaintext that predates the key being configured.
PREFIX = "fer$"


def generate_key() -> str:
    """Return a new urlsafe base64 Fernet key as text."""
    return Fernet.generate_key().decode()


def _fernet() -> Fernet:
    key = (settings.RAZER_ENCRYPTION_KEY or "").strip()
    if not key:
        raise ImproperlyConfigured(
            "RAZER_ENCRYPTION_KEY is not set. Run `python manage.py generate_key` "
            "and put the value in your .env file."
        )
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise ImproperlyConfigured(
            "RAZER_ENCRYPTION_KEY is not a valid Fernet key. Run "
            "`python manage.py generate_key` to make a new one."
        ) from exc


def encrypt(value: str) -> str:
    """Encrypt a secret for storage. Empty input stays empty."""
    if not value:
        return ""
    token = _fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"{PREFIX}{token}"


def decrypt(stored: str) -> str:
    """
    Recover a secret written by `encrypt`.

    A value without the prefix is returned unchanged: that is plaintext left
    over from before a key was configured, and refusing to read it would lock
    the account out of its own record for no gain.
    """
    if not stored:
        return ""
    if not stored.startswith(PREFIX):
        return stored
    token = stored[len(PREFIX):]
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.error(
            "Could not decrypt a stored secret. RAZER_ENCRYPTION_KEY has most "
            "likely changed since it was saved; re-enter the credential."
        )
        return ""


def is_encrypted(stored: str) -> bool:
    return bool(stored) and stored.startswith(PREFIX)
