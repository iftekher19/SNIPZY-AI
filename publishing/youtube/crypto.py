"""Encrypt OAuth tokens at rest.

The publishing database is a plain file inside ``output/.publishing``. A
refresh token in it is a standing credential for the user's YouTube channel, so
it is never stored as text: every token column holds a Fernet token produced
with a key that lives only in the deployment's environment.

Key handling, deliberately simple and dependency-free in spirit:

* ``YOUTUBE_TOKEN_ENCRYPTION_KEY`` is used as-is when it is a valid Fernet key
  (32 url-safe base64 bytes — ``TokenCipher.generate_key()``);
* anything else is treated as a passphrase and stretched with SHA-256 into a
  Fernet key, so a deployment cannot silently end up storing plaintext tokens
  because its key was a sentence rather than a base64 blob. The passphrase is
  still only as strong as the operator chose.

``cryptography`` is already in the image's lock files (a transitive dependency
of the pipeline), so this adds no new package. When it is missing anyway the
cipher refuses loudly instead of falling back to obfuscation that would look
like encryption.

Nothing in this module logs, prints or returns a decrypted value to a caller
outside the adapter.
"""
from __future__ import annotations

import base64
import hashlib

from ..errors import PublishError

# Stored tokens carry their own scheme marker so a later key rotation (or a
# second algorithm) can tell an old value from a new one and fail clearly
# instead of feeding bytes to the wrong cipher.
TOKEN_PREFIX = "fernet:v1:"


class TokenCryptoError(PublishError):
    """Tokens cannot be read or written; the account cannot be used."""

    error_class = "encryption_unavailable"
    retryable = False


def _fernet(key_text: str):
    try:
        from cryptography.fernet import Fernet
    except Exception as exc:          # pragma: no cover - image ships it
        raise TokenCryptoError(
            "The cryptography package is not available, so YouTube tokens "
            "cannot be stored or read on this deployment.") from exc

    raw = (key_text or "").strip()
    if not raw:
        raise TokenCryptoError(
            "YOUTUBE_TOKEN_ENCRYPTION_KEY is not set, so YouTube tokens cannot "
            "be stored or read. Generate one with "
            "python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\".")
    try:
        # A Fernet key is exactly 32 url-safe base64 bytes.
        candidate = raw.encode("ascii")
        if len(candidate) == 44:
            Fernet(candidate)
            return Fernet(candidate)
    except Exception:
        pass
    derived = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
    return Fernet(derived)


class TokenCipher:
    """Encrypt/decrypt one deployment's tokens."""

    def __init__(self, secret: str):
        self._secret = (secret or "").strip()

    @property
    def configured(self) -> bool:
        if not self._secret:
            return False
        try:
            _fernet(self._secret)
            return True
        except TokenCryptoError:
            return False

    @staticmethod
    def generate_key() -> str:
        from cryptography.fernet import Fernet
        return Fernet.generate_key().decode("ascii")

    def encrypt(self, value: str) -> str:
        """``value`` as an opaque token, or a ``TokenCryptoError``."""
        if not isinstance(value, str) or not value:
            raise TokenCryptoError("There is no token to encrypt.")
        token = _fernet(self._secret).encrypt(value.encode("utf-8")).decode("ascii")
        return TOKEN_PREFIX + token

    def decrypt(self, stored: str) -> str:
        """The plaintext token, or a ``TokenCryptoError`` (never a guess)."""
        if not isinstance(stored, str) or not stored.startswith(TOKEN_PREFIX):
            raise TokenCryptoError(
                "A stored YouTube token is not in a format this deployment can read.")
        try:
            raw = _fernet(self._secret).decrypt(
                stored[len(TOKEN_PREFIX):].encode("ascii"))
        except TokenCryptoError:
            raise
        except Exception as exc:
            # Wrong key, a truncated value, a token from another deployment:
            # all indistinguishable, and all unusable. The original exception
            # is not repeated: Fernet messages carry no secret, but keeping the
            # message ours means nothing provider-shaped can leak later.
            raise TokenCryptoError(
                "A stored YouTube token could not be decrypted with this "
                "deployment's YOUTUBE_TOKEN_ENCRYPTION_KEY. Reconnect the "
                "channel.") from exc
        return raw.decode("utf-8")


__all__ = ["TOKEN_PREFIX", "TokenCipher", "TokenCryptoError"]
