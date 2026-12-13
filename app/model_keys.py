"""Encryption for users' own model API keys, which are stored in the account database."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.config import Settings


class ModelKeyCipher:
    """Fernet encryption bound to the account: a row copied to another account will not decrypt."""

    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key.encode("ascii"))

    def encrypt(self, account_id: str, api_key: str) -> str:
        return self._fernet.encrypt(f"{account_id}\n{api_key}".encode()).decode("ascii")

    def decrypt(self, account_id: str, ciphertext: str) -> str | None:
        try:
            plain = self._fernet.decrypt(ciphertext.encode("ascii")).decode()
        except (InvalidToken, ValueError):
            return None
        owner, _, api_key = plain.partition("\n")
        return api_key if owner == account_id and api_key else None


def load_cipher(settings: Settings) -> tuple[ModelKeyCipher | None, str]:
    """The cipher, or None with the reason users cannot save their own key."""
    key = settings.model_key_encryption_key.strip()
    if not key:
        return None, "The server administrator has not enabled personal API keys yet."
    try:
        return ModelKeyCipher(key), ""
    except (ValueError, TypeError):
        return None, "MODEL_KEY_ENCRYPTION_KEY is not a valid Fernet key."
