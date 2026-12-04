"""Encryption of secrets at rest (Fernet / AES-128-CBC + HMAC).

The key lives in its own file (data/store.key, mode 0600), separate from the database,
so a copied or leaked backups.db does not expose secrets on its own.
"""
import os

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc:"


def _restrict(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # not supported on every filesystem (e.g. some Windows setups)


class SecretStore:
    def __init__(self, key_path):
        self.key_path = key_path
        if not os.path.exists(key_path):
            # O_EXCL avoids clobbering a key created by a racing process
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        _restrict(key_path)
        with open(key_path, "rb") as f:
            self._fernet = Fernet(f.read().strip())

    def encrypt(self, plaintext):
        if not plaintext:
            return ""
        return PREFIX + self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, stored):
        """Return plaintext. Legacy plaintext (no prefix) is returned as-is so it can be migrated.
        Returns '' if the value cannot be decrypted (e.g. key file was lost)."""
        if not stored:
            return ""
        if not stored.startswith(PREFIX):
            return stored
        try:
            return self._fernet.decrypt(stored[len(PREFIX):].encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return ""

    @staticmethod
    def is_encrypted(stored):
        return bool(stored) and stored.startswith(PREFIX)
