"""Platform adapters: one object per provider that knows how to publish a file.

Phase 1 shipped ``UploadPostAdapter``; Phase 3A adds ``YouTubeAdapter`` (Google
OAuth + YouTube Data API v3). Both implement the same ``PlatformAdapter``
protocol, and nothing in the store or the worker's claim loop changes because
of the second one.

Order matters for the default: ``UploadPostAdapter`` comes first, so a
YouTube destination that names no connected channel keeps publishing through
Upload-Post exactly as before. A destination created with a selected channel
stores ``provider = 'youtube'`` and the worker picks the direct adapter by that
name (``Publisher._adapter_for``).
"""
from __future__ import annotations

from .base import (PlatformAdapter, PublishRequest, PublishResult, adapter_for,
                   reconcile_target, RECONCILE_NOT_PUBLISHED, RECONCILE_PUBLISHED,
                   RECONCILE_UNKNOWN)


def build_adapters(config, *, http_client_factory=None, youtube_client_factory=None):
    """Every adapter this deployment can use.

    Built here (not in the worker) so tests can substitute a fake adapter, and
    so an unconfigured provider simply refuses its platforms instead of
    uploading with a blank credential.
    """
    from .upload_post import UploadPostAdapter
    from .youtube import YouTubeAdapter
    return [UploadPostAdapter(config, http_client_factory=http_client_factory),
            YouTubeAdapter(config, http_client_factory=youtube_client_factory)]


__all__ = ["PlatformAdapter", "PublishRequest", "PublishResult", "adapter_for",
           "build_adapters", "reconcile_target", "RECONCILE_NOT_PUBLISHED",
           "RECONCILE_PUBLISHED", "RECONCILE_UNKNOWN"]
