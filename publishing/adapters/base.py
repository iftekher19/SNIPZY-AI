"""The interface every publishing provider implements.

An adapter answers one question about exactly one destination: "did this file
reach platform X, and if not, may it be tried again?". It never touches the
store, the queue or the filesystem layout — the worker resolves the clip and
records the outcome, so a provider swap cannot corrupt the job state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class PublishRequest:
    """One destination of one publish job, already resolved by the worker."""

    platform: str
    video_path: str            # absolute path inside the staging directory
    filename: str              # the name the provider should see
    title: str
    description: str
    # The account profile to publish as (Upload-Post's ``user`` field). Resolved
    # at creation from the caller's own configuration — never from the target's
    # request body, and never another tenant's.
    profile: str = ""
    # The moment the job was scheduled for, for providers that take a schedule
    # of their own. Phase 1 publishes when the target becomes due, so this is
    # informational; it is passed through when a provider supports it.
    scheduled_at: Optional[str] = None
    timezone: str = "UTC"
    metadata: Dict[str, str] = field(default_factory=dict)
    # The connected account this destination publishes as (a YouTube channel
    # connected through Google OAuth). Empty for every adapter that holds one
    # credential for the whole deployment (Upload-Post).
    account_id: str = ""
    # Per-destination provider options, already validated by the API (YouTube
    # privacy, tags, category, made-for-kids). Adapters ignore what they do not
    # understand.
    options: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PublishResult:
    """What happened at the provider.

    ``not_sent`` is the adapter's *proof* that the request never left this
    process (no credential, the file vanished, the connection was refused).
    Only then may a failure be retried without risking a duplicate post; a
    failure the adapter cannot classify is treated as possibly delivered.
    """

    ok: bool
    provider_request_id: Optional[str] = None
    published_url: Optional[str] = None
    error_class: Optional[str] = None
    error_message: Optional[str] = None
    retryable: bool = False
    not_sent: bool = False

    @classmethod
    def success(cls, *, provider_request_id=None, published_url=None) -> "PublishResult":
        return cls(ok=True, provider_request_id=provider_request_id,
                   published_url=published_url)

    @classmethod
    def failure(cls, *, error_class: str, error_message: str,
                retryable: bool = False, not_sent: bool = False) -> "PublishResult":
        from ..errors import safe_message
        return cls(ok=False, error_class=error_class,
                   error_message=safe_message(error_message), retryable=retryable,
                   not_sent=not_sent)


RECONCILE_PUBLISHED = "PUBLISHED"
RECONCILE_NOT_PUBLISHED = "NOT_PUBLISHED"
RECONCILE_UNKNOWN = "UNKNOWN"


@runtime_checkable
class PlatformAdapter(Protocol):
    """``publish`` plus an *optional* ``reconcile(target)``.

    ``reconcile`` is deliberately not required: an adapter that cannot ask its
    provider what became of an upload simply does not define it, and the
    destination stays UNCERTAIN for a human. What must never happen is an
    adapter claiming "not published" without evidence, because that answer
    authorises a second upload.
    """

    name: str

    def supports(self, platform: str) -> bool:
        ...

    def publish(self, request: PublishRequest) -> PublishResult:
        ...


def reconcile_target(adapter, target: dict):
    """``(verdict, published_url, provider_request_id)`` for one target row.

    Normalises whatever ``adapter.reconcile`` returns, and answers UNKNOWN for
    every adapter that does not implement it or that raises. A reconciliation
    failure must never be read as "not published".
    """
    check = getattr(adapter, "reconcile", None)
    if not callable(check):
        return RECONCILE_UNKNOWN, None, None
    try:
        answer = check(dict(target or {}))
    except Exception:
        return RECONCILE_UNKNOWN, None, None
    if isinstance(answer, str):
        verdict, url, request_id = answer, None, None
    elif isinstance(answer, dict):
        verdict = answer.get("verdict")
        url = answer.get("published_url")
        request_id = answer.get("provider_request_id")
    else:
        return RECONCILE_UNKNOWN, None, None
    verdict = str(verdict or "").upper()
    if verdict not in (RECONCILE_PUBLISHED, RECONCILE_NOT_PUBLISHED):
        return RECONCILE_UNKNOWN, None, None
    return verdict, url, request_id


def adapter_for(platform: str, adapters: Iterable[PlatformAdapter]):
    """The first adapter that handles ``platform``, or None."""
    for adapter in adapters or ():
        try:
            if adapter.supports(platform):
                return adapter
        except Exception:      # a malformed adapter must not stop the others
            continue
    return None
