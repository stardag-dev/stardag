"""HTTP transport of :class:`~stardag.registry.APIRegistry`.

Everything that is about talking to the registry and nothing about what is
said: the base URL, authentication, the retrying sync and async clients,
gzip for large bodies, the retry of a lost exchange, rate-limit backoff,
and the mapping of error responses to :mod:`stardag.exceptions`.

A route is described once, as a :class:`Request` (method, path, body, query
and a parser for the answer), and sent by :meth:`HTTPTransport.call` or
:meth:`HTTPTransport.acall` — so the sync and async method of one route
cannot drift apart.

Every v2 refusal carries ``{"detail": {"code", "message", ...}}``; the code
is what callers branch on (:attr:`APIError.code`), never the status alone —
409 carries claim denials, late reports and conflicts, which mean different
things to different callers.
"""

from __future__ import annotations

import functools

import asyncio
import collections
import contextvars
import gzip
import json as _json
import logging
import platform
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

import httpx

from stardag._version import __version__
from stardag.config import DEFAULT_API_TIMEOUT, config_provider
from stardag.exceptions import (
    APIError,
    AuthorizationError,
    EnvironmentAccessError,
    InvalidAPIKeyError,
    InvalidTokenError,
    NotAuthenticatedError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ReferencesUnsupportedError,
    TokenExpiredError,
)
from stardag.registry._auth import StardagAPIKeyAuth, StardagTokenAuth
from stardag.registry._instance_cache import secret_fingerprint

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v2"

# Sent on every request. v2 has no version gate: the SDK and the registry
# are one release line and are upgraded together, so this identifies the
# client in logs and nothing reads it as a contract.
SDK_CLIENT_HEADERS = {
    "User-Agent": (
        f"stardag/{__version__} "
        f"(Python/{platform.python_version()}; httpx/{httpx.__version__})"
    ),
}

# Connection-pool limits for the async client, sized for a *process*: the
# client is cached per event loop on a process-wide registry, and a Modal
# container serves several scheduler ticks on one loop.
_ASYNC_MAX_CONNECTIONS = 100
_ASYNC_MAX_KEEPALIVE_CONNECTIONS = 50

# A lost exchange is retried for every method: a request that never got a
# complete answer -- no connection, no headers in time, or a body that
# stalled or was cut short -- and an answer the app did not write (a
# gateway error from the proxy in front of it).
#
# Retrying a write rests on re-delivery being safe, which holds for almost
# every v2 route: ids are client-minted, inserts are DO NOTHING, lifecycle
# transitions are idempotent by state, a retried claiming start by the same
# execution is granted, and a retried yield batch is replayed by its
# ``batch_id`` (design.md, "Registration"). Not for all of them, and the
# exceptions are known rather than assumed away: a re-delivered execution
# report (complete, fail, ...) whose first delivery landed is refused with
# ``execution_already_ended``; ``POST /builds/wake-candidates`` is a drain,
# so a re-delivery hands out a different set, and the first set waits
# out the hand-out window. Both surface as an error or a delayed wake-up,
# never as wrong state, and both were already exposed to the header-phase
# retry this loop replaces (STA-54). ``build_create`` mints the build id
# client-side when the caller does not, so it is re-sent unchanged. Tick
# summaries insert a row per delivery and are counted, so that one route
# opts out (``Request.retry``) -- of this retry, not of the rate-limit one
# below.
#
# The retry wraps the whole exchange, body read included. A retry inside
# the httpx transport cannot: the transport returns once the headers are
# in, and the body is read after it has returned, so a stall there raised
# straight to the caller.
#
# Bounded twice: by a number of retries, and by time -- no retry starts
# once the call has been going for longer than two timeouts. Two, not
# one: a timed-out attempt has by definition taken one full timeout, and
# the retry exists for exactly that case. So a call that times out gets at
# least one more attempt, and waits at most about three timeouts rather
# than four -- a renewal should not block far past the claim or lease it
# is renewing.
_MAX_TRANSIENT_RETRIES = 3
_TRANSIENT_BACKOFF_SECONDS = 0.5
_TRANSIENT_EXCEPTIONS: tuple[type[Exception], ...] = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
# The lost exchanges that cannot have been delivered: no connection was
# made, or none was free, so no byte of the request left. Every other one
# may have reached the app (``Request.gone_code``).
_UNDELIVERED_EXCEPTIONS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)
_GATEWAY_STATUSES = frozenset({502, 503, 504})
# Modal's web proxy answers 500 with a plain-text body of its own when it
# loses the request on its way to or from the container ("modal-http:
# internal error: ... Server has lost track of input"). The app never
# writes that prefix -- its errors are JSON, or Starlette's plain
# "Internal Server Error" for an unhandled one -- so it tells the two apart.
_PROXY_ERROR_PREFIX = "modal-http:"

# A rate-limit 429 is the registry refusing the request *before* its route
# runs (the v2 write guard is a router dependency), so it is a
# non-delivery: re-sending is safe on every route, ``Request.retry`` or
# not, and it never meets the second-delivery question above. What a
# retry does add is time, so it is bounded by time: the waits may add up
# to 150 s -- two full one-minute windows always fit, whatever the jitter.
# Each wait is the server's ``Retry-After`` or an exponential floor (1 s,
# 2 s, 4 s, ...), whichever is longer, capped at a minute (the window
# itself, so no limit the server enforces asks for more), plus up to a
# quarter again of jitter. Never earlier than the server asked (below the
# cap), and the floor keeps a server answering "1 s" over and over to
# about eight attempts rather than a hundred. Jittered for the same reason
# as the transient backoff: callers refused together are told the same
# moment.
#
# ``rate_limited`` is the v2 router's code, ``RATE_LIMIT`` the v1 one's;
# any other 429 (a creation quota) is not retried.
_RATE_LIMIT_CODES = frozenset({"rate_limited", "RATE_LIMIT"})
_MAX_RETRY_WAIT = 60
_MAX_RATE_LIMIT_WAIT_SECONDS = 150.0

# Above this, a JSON body is gzipped (the server's GZipRequestMiddleware
# decodes it): registration chunks compress 5-10x.
_GZIP_REQUEST_THRESHOLD_BYTES = 1024

T = TypeVar("T")

QueryParams = dict[str, str] | Sequence[tuple[str, str]]


@dataclass(frozen=True)
class Request(Generic[T]):
    """One route call: what to send, and how to read the answer."""

    method: str
    path: str
    parse: Callable[[Any], T]
    json: Any = None
    # A list value is sent as the parameter repeated (``?tag=a&tag=b``).
    params: Mapping[str, str | list[str]] = field(default_factory=dict)
    operation: str = "API call"
    # Whether a lost exchange is sent again (see ``_MAX_TRANSIENT_RETRIES``).
    # Off only for a route where a second delivery does worse than a lost
    # one. A rate-limit refusal is re-sent regardless: it was never
    # delivered (see ``_RATE_LIMIT_CODES``).
    retry: bool = True
    # The 404 code that means "already done" for this route, when a retry
    # of an attempt that may have been delivered gets it: a delete re-sent
    # after its answer was lost finds nothing left to delete, because the
    # first delivery deleted it (STA-174). Such a 404 is then read as
    # success (``parse(None)``). A 404 on an attempt with no possibly
    # delivered predecessor still raises -- the thing was never there --
    # as does any 404 on a route that leaves this unset.
    gone_code: str | None = None


def gzip_json_body(body: object) -> tuple[bytes | None, dict[str, str]]:
    """Serialize a JSON body, gzipped when worthwhile: ``(content, headers)``."""
    if body is None:
        return None, {}
    encoded = _json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if len(encoded) < _GZIP_REQUEST_THRESHOLD_BYTES:
        return encoded, headers
    headers["Content-Encoding"] = "gzip"
    return gzip.compress(encoded), headers


_retry_counts: collections.Counter[str] = collections.Counter()
_retry_counts_lock = threading.Lock()


# When the call that last returned on this context could first have
# reached the server: the send time of its earliest attempt that the rate
# limit did not refuse. A rate-limited attempt was never delivered; any
# other may have been, even one that then timed out.
_delivered_no_earlier_than: contextvars.ContextVar[float | None] = (
    contextvars.ContextVar("stardag_registry_delivered_no_earlier_than", default=None)
)


def last_call_delivered_no_earlier_than() -> float | None:
    """``time.monotonic()`` at which the last call that returned on this
    context could first have reached the server, or None if none has.

    A caller timing a server-side TTL from its own request (the scheduler
    lease) anchors here rather than at the moment it called: still before
    every attempt that may have been delivered, so the estimate stays
    conservative, but after any rate-limit wait, which would otherwise
    make a lease granted just now look already lapsed.
    """
    return _delivered_no_earlier_than.get()


def transport_retry_counts() -> dict[str, int]:
    """How many exchanges this process has retried, by cause.

    A cause is an exception class name (``ReadTimeout``), ``HTTP <status>``,
    or ``HTTP 500 (proxy)`` for the proxy's own error page.
    Every retry is also logged as a warning; this is the same tally in a form
    a harness can read without parsing logs.
    """
    with _retry_counts_lock:
        return dict(_retry_counts)


def _transient_cause(response: httpx.Response) -> str | None:
    """Why ``response`` is not the app's answer, or None if it is."""
    status = response.status_code
    if status in _GATEWAY_STATUSES:
        return f"HTTP {status}"
    if status == 500 and response.text.lstrip().startswith(_PROXY_ERROR_PREFIX):
        return f"HTTP {status} (proxy)"
    return None


def _note_retry(
    request: Request[Any], cause: str, detail: str, retry: int, delay: float
) -> None:
    with _retry_counts_lock:
        _retry_counts[cause] += 1
    logger.warning(
        "Registry %s %s got no complete answer (%s: %s); retrying in %.1fs "
        "(retry %d of %d).",
        request.method,
        request.path,
        cause,
        detail,
        delay,
        retry,
        _MAX_TRANSIENT_RETRIES,
    )


def _transient_delay(retry: int) -> float:
    """Exponential backoff with full jitter: up to 0.5 s, 1 s, 2 s.

    Jittered because the callers are many: every worker and tick meeting
    the same stall would otherwise re-send in lockstep.
    """
    return random.uniform(0, _TRANSIENT_BACKOFF_SECONDS * 2 ** (retry - 1))


def _rate_limit_delay(retry_after: int, retry: int, waited: float) -> float | None:
    """How long to wait before re-sending a rate-limited request for the
    ``retry``-th time (from 1), or None once the time budget is spent."""
    floor = 2 ** min(retry - 1, 6)
    base = float(min(max(retry_after, floor), _MAX_RETRY_WAIT))
    delay = base + random.uniform(0, base / 4)
    if waited + delay > _MAX_RATE_LIMIT_WAIT_SECONDS:
        return None
    return delay


def _note_rate_limited(request: Request[Any], retry: int, delay: float) -> None:
    with _retry_counts_lock:
        _retry_counts["HTTP 429"] += 1
    logger.warning(
        "Registry %s %s was rate-limited (HTTP 429); retrying in %.1fs (retry %d).",
        request.method,
        request.path,
        delay,
        retry,
    )


def _retry_after_seconds(response: httpx.Response) -> int:
    """The ``Retry-After`` header as whole seconds (1 when absent or not a
    number of seconds)."""
    try:
        return max(int(response.headers.get("Retry-After", 1)), 1)
    except (TypeError, ValueError):
        return 1


def _already_gone(
    request: Request[Any], error: NotFoundError, maybe_delivered: bool
) -> bool:
    """Whether a 404 is the answer to an earlier delivery of this request
    that landed but whose answer was lost (see ``Request.gone_code``).

    ``maybe_delivered`` is whether any earlier attempt retried as lost may
    have reached the app: one that timed out reading or was cut short may
    have run, and a gateway error may come back after the app answered;
    one that never connected (``_UNDELIVERED_EXCEPTIONS``) cannot have. It
    holds whatever came between: a rate-limit refusal or a failed connect
    was never delivered, but does not undo an earlier attempt that was.
    """
    if (
        request.gone_code is None
        or not maybe_delivered
        or error.code != request.gone_code
    ):
        return False
    logger.warning(
        "Registry %s %s answered 404 %s after a retry of an attempt whose "
        "answer was lost; reading it as already done by that attempt.",
        request.method,
        request.path,
        error.code,
    )
    return True


#: Request fields the SDK sends only for completed task references.
_REFERENCE_FIELDS = frozenset({"is_reference", "allow_reference_completion"})


def _refuses_reference_field(raw: Any) -> bool:
    """An older registry's refusal of a completed-task-reference field (a
    registration item's ``is_reference``, a build's
    ``allow_reference_completion``): FastAPI's 422 with an
    ``extra_forbidden`` error located at it. The SDK sends either only when
    references are in use, so this is exactly "the registry predates
    references"; any other 422 is not."""
    if not isinstance(raw, list):
        return False
    return any(
        isinstance(err, dict)
        and err.get("type") == "extra_forbidden"
        and bool(_REFERENCE_FIELDS.intersection(err.get("loc") or ()))
        for err in raw
    )


def _json_or_none(response: httpx.Response) -> Any:
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


class HTTPTransport:
    """The registry's HTTP plumbing. See the module docstring."""

    def __init__(
        self,
        api_url: str | None = None,
        timeout: float | None = None,
        environment_id: str | None = None,
        api_key: str | None = None,
    ):
        config = config_provider.get()
        reg = config.registry
        resolved_url = api_url or (reg.url if reg else None)
        if not resolved_url:
            raise ValueError(
                "APIRegistry requires a registry URL. "
                "Set STARDAG_API_URL or configure a profile with a registry."
            )
        self.api_url = resolved_url.rstrip("/")
        self.timeout = (
            timeout
            if timeout is not None
            else (reg.timeout if reg else DEFAULT_API_TIMEOUT)
        )
        self.environment_id = environment_id or (reg.environment_id if reg else None)

        resolved_api_key = api_key or (
            reg.auth.api_key.get_secret_value() if reg and reg.auth.api_key else None
        )
        self._auth: httpx.Auth | None
        # What decides which environment answers, for the instance-body
        # cache's partition (``_instance_cache``): the key itself with
        # API-key auth (the server reads the environment off the key, so a
        # configured environment id may not be the one answering), the
        # workspace and environment otherwise. Never the raw key: its
        # fingerprint, derived lazily (``cache_identity``) since the KDF
        # is deliberately slow and most clients never touch the cache.
        self._cache_workspace_id: str = (reg.workspace_id if reg else "") or ""
        if resolved_api_key:
            self._auth = StardagAPIKeyAuth(resolved_api_key)
        elif reg and reg.auth.access_token:
            self._auth = StardagTokenAuth(
                access_token=reg.auth.access_token.get_secret_value(),
                workspace_id=reg.workspace_id,
                user_email=reg.auth.user_email,
                registry_url=reg.url,
                registry_name=config.context.registry_name,
            )
            if not self.environment_id:
                logger.warning(
                    "APIRegistry: JWT auth requires environment_id. "
                    "Run 'stardag config set environment <id>' to set it."
                )
        else:
            self._auth = None
            logger.warning(
                "APIRegistry initialized without authentication. "
                "Run 'stardag auth login' or set STARDAG_API_KEY env var."
            )
        self._client: httpx.Client | None = None
        self._async_client: httpx.AsyncClient | None = None
        self._async_client_loop: asyncio.AbstractEventLoop | None = None

    @functools.cached_property
    def cache_identity(self) -> tuple[str, ...]:
        """The instance-body cache's partition identity (see ``__init__``)."""
        if isinstance(self._auth, StardagAPIKeyAuth):
            return ("api-key", secret_fingerprint(self._auth.api_key))
        return ("environment", self._cache_workspace_id, self.environment_id or "")

    # -- clients -----------------------------------------------------------------

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.timeout,
                auth=self._auth,
                headers=SDK_CLIENT_HEADERS,
            )
        return self._client

    @property
    def async_client(self) -> httpx.AsyncClient:
        """The async client of the running loop, rebuilt when the loop
        changes (frameworks such as Prefect run tasks on fresh loops)."""
        try:
            current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._async_client is None or self._async_client_loop is not current_loop:
            old_client = self._async_client
            if old_client is not None:
                try:
                    if self._async_client_loop and self._async_client_loop.is_running():
                        self._async_client_loop.call_soon_threadsafe(
                            lambda c=old_client: asyncio.ensure_future(c.aclose())
                        )
                except Exception:
                    pass
            self._async_client = httpx.AsyncClient(
                timeout=self.timeout,
                auth=self._auth,
                limits=httpx.Limits(
                    max_connections=_ASYNC_MAX_CONNECTIONS,
                    max_keepalive_connections=_ASYNC_MAX_KEEPALIVE_CONNECTIONS,
                    keepalive_expiry=5,
                ),
                headers=SDK_CLIENT_HEADERS,
            )
            self._async_client_loop = current_loop
        return self._async_client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    async def aclose(self) -> None:
        if self._async_client is not None:
            await self._async_client.aclose()
            self._async_client = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.aclose()
        return False

    # -- requests ----------------------------------------------------------------

    def _base_params(self) -> dict[str, str]:
        """With JWT auth the environment travels as a query parameter."""
        if isinstance(self._auth, StardagTokenAuth) and self.environment_id:
            return {"environment_id": self.environment_id}
        return {}

    def _kwargs(self, request: Request[Any]) -> tuple[str, dict[str, Any]]:
        content, headers = gzip_json_body(request.json)
        kwargs: dict[str, Any] = {"params": {**self._base_params(), **request.params}}
        if content is not None:
            kwargs["content"] = content
            kwargs["headers"] = headers
        return f"{self.api_url}{API_PREFIX}{request.path}", kwargs

    def _may_retry(
        self,
        request: Request[Any],
        retries: int,
        started: float,
        rate_limit_waited: float = 0.0,
    ) -> bool:
        # Time spent waiting out a rate limit is not the exchange's: it
        # would otherwise leave a lost answer after a minute's wait with no
        # retry at all.
        return (
            request.retry
            and retries < _MAX_TRANSIENT_RETRIES
            and time.monotonic() - started - rate_limit_waited < 2 * self.timeout
        )

    def call(self, request: Request[T]) -> T:
        url, kwargs = self._kwargs(request)
        transient = rate_limited = 0
        maybe_delivered = False
        rate_limit_waited = 0.0
        started = time.monotonic()
        anchor: float | None = None
        while True:
            sent = time.monotonic()
            if anchor is None:
                anchor = sent
            try:
                response = self.client.request(request.method, url, **kwargs)
            except _TRANSIENT_EXCEPTIONS as e:
                if not self._may_retry(request, transient, started, rate_limit_waited):
                    raise
                transient += 1
                if not isinstance(e, _UNDELIVERED_EXCEPTIONS):
                    maybe_delivered = True
                delay = _transient_delay(transient)
                _note_retry(request, type(e).__name__, str(e), transient, delay)
                time.sleep(delay)
                continue
            cause = _transient_cause(response)
            if cause is not None and self._may_retry(
                request, transient, started, rate_limit_waited
            ):
                transient += 1
                maybe_delivered = True
                delay = _transient_delay(transient)
                _note_retry(request, cause, response.text[:120], transient, delay)
                time.sleep(delay)
                continue
            try:
                self.raise_for_error(response, request.operation)
            except NotFoundError as e:
                if not _already_gone(request, e, maybe_delivered):
                    raise
                _delivered_no_earlier_than.set(anchor)
                return request.parse(None)
            except RateLimitError as e:
                delay = _rate_limit_delay(
                    e.retry_after, rate_limited + 1, rate_limit_waited
                )
                if delay is None:
                    raise
                rate_limited += 1
                rate_limit_waited += delay
                if anchor == sent:
                    anchor = None  # this attempt was never delivered
                _note_rate_limited(request, rate_limited, delay)
                time.sleep(delay)
                continue
            _delivered_no_earlier_than.set(anchor)
            return request.parse(_json_or_none(response))

    async def acall(self, request: Request[T]) -> T:
        url, kwargs = self._kwargs(request)
        transient = rate_limited = 0
        maybe_delivered = False
        rate_limit_waited = 0.0
        started = time.monotonic()
        anchor: float | None = None
        while True:
            sent = time.monotonic()
            if anchor is None:
                anchor = sent
            try:
                response = await self.async_client.request(
                    request.method, url, **kwargs
                )
            except _TRANSIENT_EXCEPTIONS as e:
                if not self._may_retry(request, transient, started, rate_limit_waited):
                    raise
                transient += 1
                if not isinstance(e, _UNDELIVERED_EXCEPTIONS):
                    maybe_delivered = True
                delay = _transient_delay(transient)
                _note_retry(request, type(e).__name__, str(e), transient, delay)
                await asyncio.sleep(delay)
                continue
            cause = _transient_cause(response)
            if cause is not None and self._may_retry(
                request, transient, started, rate_limit_waited
            ):
                transient += 1
                maybe_delivered = True
                delay = _transient_delay(transient)
                _note_retry(request, cause, response.text[:120], transient, delay)
                await asyncio.sleep(delay)
                continue
            try:
                self.raise_for_error(response, request.operation)
            except NotFoundError as e:
                if not _already_gone(request, e, maybe_delivered):
                    raise
                _delivered_no_earlier_than.set(anchor)
                return request.parse(None)
            except RateLimitError as e:
                delay = _rate_limit_delay(
                    e.retry_after, rate_limited + 1, rate_limit_waited
                )
                if delay is None:
                    raise
                rate_limited += 1
                rate_limit_waited += delay
                if anchor == sent:
                    anchor = None  # this attempt was never delivered
                _note_rate_limited(request, rate_limited, delay)
                await asyncio.sleep(delay)
                continue
            _delivered_no_earlier_than.set(anchor)
            return request.parse(_json_or_none(response))

    def raise_for_error(self, response: httpx.Response, operation: str) -> None:
        """Map an error response to the SDK's exceptions (no-op below 400).

        The structured ``detail`` (``{"code", "message", ...}``) is kept on
        the exception as ``payload``; :attr:`APIError.code` reads it.
        """
        status_code = response.status_code
        if status_code < 400:
            return
        payload: dict[str, Any] | None = None
        detail: str | None
        try:
            raw = response.json().get("detail")
        except Exception:
            raw = None
            detail = response.text[:200] if response.text else None
        else:
            if isinstance(raw, dict):
                payload = raw
                detail = str(raw.get("message") or raw)
            elif raw is None:
                detail = response.text[:200] if response.text else None
            else:
                detail = str(raw)

        if status_code == 401:
            lowered = (detail or "").lower()
            if "expired" in lowered:
                raise TokenExpiredError(detail)
            if "api key" in lowered:
                raise InvalidAPIKeyError(detail)
            if "not authenticated" in lowered or not detail:
                raise NotAuthenticatedError(detail)
            raise InvalidTokenError(detail)
        if status_code == 403:
            if "environment" in (detail or "").lower():
                raise EnvironmentAccessError(
                    environment_id=self.environment_id, detail=detail
                )
            raise AuthorizationError(f"{operation} access denied", detail=detail)
        if status_code == 404:
            raise NotFoundError(
                f"{operation}: resource not found", detail=detail, payload=payload
            )
        if status_code == 429:
            codes = ((payload or {}).get(key) for key in ("code", "error_code"))
            if any(isinstance(c, str) and c in _RATE_LIMIT_CODES for c in codes):
                raise RateLimitError(
                    retry_after=_retry_after_seconds(response),
                    detail=detail,
                    payload=payload,
                )
            raise QuotaExceededError(detail=detail)
        if status_code == 422 and _refuses_reference_field(raw):
            raise ReferencesUnsupportedError(detail=detail)
        raise APIError(
            f"{operation} failed",
            status_code=status_code,
            detail=detail,
            payload=payload,
        )
