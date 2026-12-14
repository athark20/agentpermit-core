"""The AgentPermit clients.

:class:`AgentPermitClient` (blocking) and :class:`AsyncAgentPermitClient` (asyncio)
expose the same four operations:

``request_action``
    Ask the gateway to run a governed action. Returns the decision as data - ALLOW,
    DENY and REQUIRE_APPROVAL are all ordinary answers, not exceptions.
``get_status`` / ``wait_for_outcome``
    Follow a request that is waiting for a human approver.
``execute``
    The three above in one call: run the action or raise the reason it did not run.
``list_actions``
    The governed actions and their parameter schemas, for building agent tools.

Design rules the clients hold to:

* **Fail closed.** A network error, an HTTP error or an answer the SDK cannot read is
  an exception. Nothing but an explicit executed outcome is ever reported as success.
* **Retries reuse the idempotency key.** Only calls that produced no decision are
  retried, and always with the identical request, so an action cannot run twice.
* **A decision is final for the call.** A DENY is never retried: the gateway counts
  denials and quarantines an agent that keeps trying.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

import httpx

from . import _core
from ._core import PreparedRequest, RetryPolicy
from .auth import TokenSource, resolve_token, resolve_token_async
from .catalog import ActionSpec, parse_tools_list
from .errors import ConfigurationError, IdempotencyKeyConflict, ProtocolError, TransportError
from .models import ActionResult

__all__ = ["AgentPermitClient", "AsyncAgentPermitClient", "RetryPolicy"]

logger = logging.getLogger("agentpermit")

_DEFAULT_TIMEOUT = 30.0


class _ClientBase:
    """Configuration and the pure halves of each operation."""

    def __init__(
        self,
        base_url: str,
        *,
        agent_id: str,
        token: TokenSource = None,
        headers: Mapping[str, str] | None = None,
        retry: RetryPolicy | None = None,
        verify_payload_hash: bool = False,
    ) -> None:
        self._base_url = _core.normalise_base_url(base_url)
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ConfigurationError("agent_id is required: the id this agent is registered under in AgentPermit")
        self._agent_id = agent_id.strip()
        self._token = token
        self._headers = dict(headers) if headers else {}
        self._retry = retry or RetryPolicy()
        self._verify_payload_hash = verify_payload_hash

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def agent_id(self) -> str:
        return self._agent_id

    # -- request / response halves ------------------------------------------------------

    def _prepare_action(
        self,
        token: str | None,
        action_id: str,
        parameters: Mapping[str, Any],
        idempotency_key: str,
        options: Mapping[str, Any],
    ) -> PreparedRequest:
        return _core.build_action_request(
            base_url=self._base_url,
            action_id=action_id,
            agent_id=options.get("agent_id") or self._agent_id,
            parameters=parameters,
            idempotency_key=idempotency_key,
            token=token,
            extra_headers=self._headers,
            initiating_user_id=options.get("initiating_user_id"),
            root_agent_id=options.get("root_agent_id"),
            correlation_id=options.get("correlation_id"),
            business_context=options.get("business_context"),
            delegation_chain=options.get("delegation_chain"),
        )

    def _read_action(self, prepared: PreparedRequest, action_id: str, status: int, content: bytes) -> ActionResult:
        payload = _core.read_success(status, content)
        result = ActionResult.from_response(payload, expected_payload_hash=prepared.expected_payload_hash)
        requested = action_id.strip()
        if result.action_id and result.action_id.lower() != requested.lower():
            # The gateway matched the key to an earlier request for another action and
            # replayed that. Its decision says nothing about the action asked for now.
            raise IdempotencyKeyConflict(
                f"idempotency key {prepared.idempotency_key!r} already belongs to a request for "
                f"{result.action_id!r}; the gateway replayed that request instead of evaluating "
                f"{requested!r}. Use a key that identifies this action.",
                idempotency_key=prepared.idempotency_key or "",
                requested_action_id=requested,
                recorded_action_id=result.action_id,
            )
        if self._verify_payload_hash and result.payload_hash_verified is False:
            raise ProtocolError(
                "the gateway recorded a different payload hash than the SDK computed for the "
                f"parameters it sent (sent {result.expected_payload_hash}, recorded {result.payload_hash})"
            )
        return result

    def _log_retry(self, prepared: PreparedRequest, attempt: int, why: str, delay: float) -> None:
        logger.warning(
            "AgentPermit %s %s did not complete (%s); retry %d of %d in %.2fs with the same request",
            prepared.method,
            prepared.url,
            why,
            attempt,
            self._retry.max_attempts - 1,
            delay,
        )

    def _transport_error(self, prepared: PreparedRequest, attempts: int, exc: Exception) -> TransportError:
        hint = " The outcome is unknown: retry later with the same idempotency key." if prepared.idempotency_key else ""
        return TransportError(
            f"could not reach the AgentPermit gateway after {attempts} attempt(s): {type(exc).__name__}: {exc}.{hint}",
            idempotency_key=prepared.idempotency_key,
        )


def _request_options(
    initiating_user_id: str | None,
    root_agent_id: str | None,
    correlation_id: str | None,
    business_context: Mapping[str, Any] | None,
    delegation_chain: Sequence[Mapping[str, Any]] | None,
    agent_id: str | None,
) -> dict[str, Any]:
    return {
        "initiating_user_id": initiating_user_id,
        "root_agent_id": root_agent_id,
        "correlation_id": correlation_id,
        "business_context": business_context,
        "delegation_chain": delegation_chain,
        "agent_id": agent_id,
    }


def _request_id_of(target: ActionResult | str) -> tuple[ActionResult | None, str]:
    if isinstance(target, ActionResult):
        if not target.action_request_id:
            raise ConfigurationError("this result has no action_request_id to follow")
        return target, target.action_request_id
    return None, str(target)


class AgentPermitClient(_ClientBase):
    """Blocking client for the AgentPermit gateway.

    Example::

        from agentpermit import AgentPermitClient, derive_idempotency_key

        with AgentPermitClient("http://localhost:8080", agent_id="demo-agent") as permit:
            result = permit.request_action(
                "Refund.Issue",
                {"customerId": "CUST-1", "amount": 100, "currency": "AED", "reason": "Damaged item"},
                idempotency_key=derive_idempotency_key("order-8841", "refund"),
            )
            if result.executed:
                print(result.target_resource_id, result.receipt_number)

    Parameters
    ----------
    base_url:
        The gateway's address. In production this is the API Management front door,
        for example ``https://YOUR_APIM.azure-api.net/agentpermit``.
    agent_id:
        The id this agent is registered under. In production the gateway derives the
        agent from the access token and refuses a request whose ``agent_id`` does not
        match it; locally (no token) this value identifies the agent.
    token:
        A bearer token, or a callable returning the current one. See :mod:`agentpermit.auth`.
    headers:
        Extra headers for every request (for example an API Management subscription key).
    timeout:
        Seconds allowed for one HTTP exchange. The gateway executes an allowed action
        before it answers, so this must cover the target system's own latency.
    retry:
        A :class:`RetryPolicy`. Retries always resend the identical request.
    verify_payload_hash:
        When true, raise :class:`~agentpermit.errors.ProtocolError` if the gateway's
        recorded payload hash differs from the one computed for what was sent.
        Off by default; the comparison is always available as
        ``ActionResult.payload_hash_verified``.
    http_client:
        A preconfigured ``httpx.Client`` (proxies, mutual TLS). Its own timeout applies
        instead of ``timeout``, and the SDK will not close it. Leave redirects off.
    transport:
        An ``httpx`` transport, mainly for tests (see :mod:`agentpermit.testing`).
    """

    def __init__(
        self,
        base_url: str,
        *,
        agent_id: str,
        token: TokenSource = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        retry: RetryPolicy | None = None,
        verify_payload_hash: bool = False,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url,
            agent_id=agent_id,
            token=token,
            headers=headers,
            retry=retry,
            verify_payload_hash=verify_payload_hash,
        )
        if http_client is not None and transport is not None:
            raise ConfigurationError("pass either http_client or transport, not both")
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, transport=transport, follow_redirects=False)
        self._sleep: Callable[[float], None] = time.sleep
        self._clock: Callable[[], float] = time.monotonic

    # -- lifecycle ------------------------------------------------------------------------

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> AgentPermitClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- transport ------------------------------------------------------------------------

    def _send(self, prepared: PreparedRequest) -> tuple[int, bytes]:
        attempts = 0
        while True:
            attempts += 1
            try:
                response = self._http.request(
                    prepared.method, prepared.url, headers=prepared.headers, content=prepared.content
                )
            except httpx.TransportError as exc:
                if attempts >= self._retry.max_attempts:
                    raise self._transport_error(prepared, attempts, exc) from exc
                delay = self._retry.delay(attempts)
                self._log_retry(prepared, attempts, type(exc).__name__, delay)
                self._sleep(delay)
                continue
            status = response.status_code
            if 200 <= status < 300:
                return status, response.content
            if self._retry.should_retry(status) and attempts < self._retry.max_attempts:
                delay = self._retry.delay(attempts, _core.parse_retry_after(response.headers.get("Retry-After")))
                self._log_retry(prepared, attempts, f"HTTP {status}", delay)
                self._sleep(delay)
                continue
            raise _core.error_from_response(status, response.content, idempotency_key=prepared.idempotency_key)

    # -- operations -----------------------------------------------------------------------

    def request_action(
        self,
        action_id: str,
        parameters: Mapping[str, Any],
        *,
        idempotency_key: str,
        initiating_user_id: str | None = None,
        root_agent_id: str | None = None,
        correlation_id: str | None = None,
        business_context: Mapping[str, Any] | None = None,
        delegation_chain: Sequence[Mapping[str, Any]] | None = None,
        agent_id: str | None = None,
    ) -> ActionResult:
        """Ask the gateway to run ``action_id`` with ``parameters``.

        Returns an :class:`ActionResult` for every decision. Check ``result.outcome``
        (or ``result.executed`` / ``result.pending_approval`` / ``result.denied``), or
        call ``result.raise_for_outcome()``.

        ``idempotency_key`` is required and caller-owned: it names this logical action.
        Calling again with the same key and parameters is always safe and returns the
        current state of the same request (``result.replayed`` is true).

        ``initiating_user_id`` names the person the agent is acting for. With a
        delegated token the gateway takes this from the token instead and refuses a
        value that disagrees.
        """
        options = _request_options(
            initiating_user_id, root_agent_id, correlation_id, business_context, delegation_chain, agent_id
        )
        prepared = self._prepare_action(resolve_token(self._token), action_id, parameters, idempotency_key, options)
        status, content = self._send(prepared)
        return self._read_action(prepared, action_id, status, content)

    def _fetch_status(self, request_id: str, previous: ActionResult | None) -> ActionResult:
        prepared = _core.build_status_request(
            base_url=self._base_url,
            action_request_id=request_id,
            token=resolve_token(self._token),
            extra_headers=self._headers,
        )
        status, content = self._send(prepared)
        return ActionResult.from_status(_core.read_success(status, content), previous=previous)

    def get_status(self, action_request_id: str) -> ActionResult:
        """The current state of a request, by the id the gateway returned for it."""
        return self._fetch_status(action_request_id, None)

    def wait_for_outcome(
        self,
        target: ActionResult | str,
        *,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        max_poll_interval: float = 15.0,
    ) -> ActionResult:
        """Poll until the request stops changing or ``timeout`` seconds pass.

        ``target`` is a result from :meth:`request_action` or an action request id.
        Returns the latest state either way - check ``result.terminal``. The gateway
        does not push a notification when an approver decides, and it only marks an
        approval expired when someone opens it, so the timeout here is the caller's
        own patience, not the approval's deadline.
        """
        previous, request_id = _request_id_of(target)
        latest = previous
        if latest is None:
            latest = self._fetch_status(request_id, None)
        if latest.terminal:
            return latest
        poller = _core.Poller(timeout, poll_interval, max_poll_interval, clock=self._clock)
        while True:
            delay = poller.next_delay()
            if delay is None:
                return latest
            self._sleep(delay)
            latest = self._fetch_status(request_id, previous or latest)
            if latest.terminal:
                return latest

    def execute(
        self,
        action_id: str,
        parameters: Mapping[str, Any],
        *,
        idempotency_key: str,
        wait_timeout: float = 300.0,
        poll_interval: float = 2.0,
        initiating_user_id: str | None = None,
        root_agent_id: str | None = None,
        correlation_id: str | None = None,
        business_context: Mapping[str, Any] | None = None,
        delegation_chain: Sequence[Mapping[str, Any]] | None = None,
        agent_id: str | None = None,
    ) -> ActionResult:
        """Run the action, or raise the reason it did not run.

        Requests the action, waits up to ``wait_timeout`` seconds if it needs a human
        approver, and returns only an executed result. Otherwise raises a subclass of
        :class:`~agentpermit.errors.ActionNotExecuted` - ``ActionDenied``,
        ``ApprovalRejected``, ``ApprovalExpired``, ``ApprovalPending`` (still waiting
        when the timeout ran out), ``ExecutionFailed`` - each carrying the full result.
        """
        result = self.request_action(
            action_id,
            parameters,
            idempotency_key=idempotency_key,
            initiating_user_id=initiating_user_id,
            root_agent_id=root_agent_id,
            correlation_id=correlation_id,
            business_context=business_context,
            delegation_chain=delegation_chain,
            agent_id=agent_id,
        )
        if not result.terminal and wait_timeout > 0:
            result = self.wait_for_outcome(result, timeout=wait_timeout, poll_interval=poll_interval)
        return result.raise_for_outcome()

    def list_actions(self, only: Iterable[str] | None = None) -> list[ActionSpec]:
        """The governed actions this gateway exposes, with their parameter schemas.

        ``only`` restricts the list to specific action ids and keeps that order.
        """
        prepared = _core.build_mcp_request(
            base_url=self._base_url,
            method="tools/list",
            params=None,
            token=resolve_token(self._token),
            extra_headers=self._headers,
        )
        status, content = self._send(prepared)
        result = _core.parse_mcp_result(_core.read_success(status, content))
        return parse_tools_list(result, only=only)


class AsyncAgentPermitClient(_ClientBase):
    """asyncio client for the AgentPermit gateway. Same operations as :class:`AgentPermitClient`.

    ``token`` may also be a callable returning an awaitable.
    """

    def __init__(
        self,
        base_url: str,
        *,
        agent_id: str,
        token: TokenSource = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        retry: RetryPolicy | None = None,
        verify_payload_hash: bool = False,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url,
            agent_id=agent_id,
            token=token,
            headers=headers,
            retry=retry,
            verify_payload_hash=verify_payload_hash,
        )
        if http_client is not None and transport is not None:
            raise ConfigurationError("pass either http_client or transport, not both")
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False)
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._clock: Callable[[], float] = time.monotonic

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncAgentPermitClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _send(self, prepared: PreparedRequest) -> tuple[int, bytes]:
        attempts = 0
        while True:
            attempts += 1
            try:
                response = await self._http.request(
                    prepared.method, prepared.url, headers=prepared.headers, content=prepared.content
                )
            except httpx.TransportError as exc:
                if attempts >= self._retry.max_attempts:
                    raise self._transport_error(prepared, attempts, exc) from exc
                delay = self._retry.delay(attempts)
                self._log_retry(prepared, attempts, type(exc).__name__, delay)
                await self._sleep(delay)
                continue
            status = response.status_code
            if 200 <= status < 300:
                return status, response.content
            if self._retry.should_retry(status) and attempts < self._retry.max_attempts:
                delay = self._retry.delay(attempts, _core.parse_retry_after(response.headers.get("Retry-After")))
                self._log_retry(prepared, attempts, f"HTTP {status}", delay)
                await self._sleep(delay)
                continue
            raise _core.error_from_response(status, response.content, idempotency_key=prepared.idempotency_key)

    async def request_action(
        self,
        action_id: str,
        parameters: Mapping[str, Any],
        *,
        idempotency_key: str,
        initiating_user_id: str | None = None,
        root_agent_id: str | None = None,
        correlation_id: str | None = None,
        business_context: Mapping[str, Any] | None = None,
        delegation_chain: Sequence[Mapping[str, Any]] | None = None,
        agent_id: str | None = None,
    ) -> ActionResult:
        """See :meth:`AgentPermitClient.request_action`."""
        options = _request_options(
            initiating_user_id, root_agent_id, correlation_id, business_context, delegation_chain, agent_id
        )
        token = await resolve_token_async(self._token)
        prepared = self._prepare_action(token, action_id, parameters, idempotency_key, options)
        status, content = await self._send(prepared)
        return self._read_action(prepared, action_id, status, content)

    async def _fetch_status(self, request_id: str, previous: ActionResult | None) -> ActionResult:
        prepared = _core.build_status_request(
            base_url=self._base_url,
            action_request_id=request_id,
            token=await resolve_token_async(self._token),
            extra_headers=self._headers,
        )
        status, content = await self._send(prepared)
        return ActionResult.from_status(_core.read_success(status, content), previous=previous)

    async def get_status(self, action_request_id: str) -> ActionResult:
        """See :meth:`AgentPermitClient.get_status`."""
        return await self._fetch_status(action_request_id, None)

    async def wait_for_outcome(
        self,
        target: ActionResult | str,
        *,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        max_poll_interval: float = 15.0,
    ) -> ActionResult:
        """See :meth:`AgentPermitClient.wait_for_outcome`."""
        previous, request_id = _request_id_of(target)
        latest = previous
        if latest is None:
            latest = await self._fetch_status(request_id, None)
        if latest.terminal:
            return latest
        poller = _core.Poller(timeout, poll_interval, max_poll_interval, clock=self._clock)
        while True:
            delay = poller.next_delay()
            if delay is None:
                return latest
            await self._sleep(delay)
            latest = await self._fetch_status(request_id, previous or latest)
            if latest.terminal:
                return latest

    async def execute(
        self,
        action_id: str,
        parameters: Mapping[str, Any],
        *,
        idempotency_key: str,
        wait_timeout: float = 300.0,
        poll_interval: float = 2.0,
        initiating_user_id: str | None = None,
        root_agent_id: str | None = None,
        correlation_id: str | None = None,
        business_context: Mapping[str, Any] | None = None,
        delegation_chain: Sequence[Mapping[str, Any]] | None = None,
        agent_id: str | None = None,
    ) -> ActionResult:
        """See :meth:`AgentPermitClient.execute`."""
        result = await self.request_action(
            action_id,
            parameters,
            idempotency_key=idempotency_key,
            initiating_user_id=initiating_user_id,
            root_agent_id=root_agent_id,
            correlation_id=correlation_id,
            business_context=business_context,
            delegation_chain=delegation_chain,
            agent_id=agent_id,
        )
        if not result.terminal and wait_timeout > 0:
            result = await self.wait_for_outcome(result, timeout=wait_timeout, poll_interval=poll_interval)
        return result.raise_for_outcome()

    async def list_actions(self, only: Iterable[str] | None = None) -> list[ActionSpec]:
        """See :meth:`AgentPermitClient.list_actions`."""
        prepared = _core.build_mcp_request(
            base_url=self._base_url,
            method="tools/list",
            params=None,
            token=await resolve_token_async(self._token),
            extra_headers=self._headers,
        )
        status, content = await self._send(prepared)
        result = _core.parse_mcp_result(_core.read_success(status, content))
        return parse_tools_list(result, only=only)
