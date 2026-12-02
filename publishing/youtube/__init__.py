"""Direct YouTube publishing: OAuth, encrypted account storage, resumable upload.

Phase 3A keeps Upload-Post where it is. A publish job carries its own choice of
provider per destination (``publishing_targets.provider``), so a YouTube target
connected through Google OAuth is uploaded by :class:`publishing.adapters.youtube.YouTubeAdapter`
while every other destination — and any YouTube destination without a selected
account — still goes through Upload-Post.

Nothing here changes the worker's claim, lease, dispatch or UNCERTAIN rules: the
adapter is one more implementation of ``PlatformAdapter``.
"""
from __future__ import annotations

from .accounts import AccountError, YouTubeAccounts
from .client import GoogleClient
from .crypto import TokenCipher, TokenCryptoError

__all__ = ["AccountError", "GoogleClient", "TokenCipher", "TokenCryptoError",
           "YouTubeAccounts"]
