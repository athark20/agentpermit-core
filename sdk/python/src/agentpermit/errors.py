"""Exceptions raised by the AgentPermit SDK.

Two families, deliberately separate:

* **The call did not complete** - :class:`TransportError`, :class:`GatewayError`,
  :class:`ProtocolError`. The outcome is unknown or the request was refused before a
  decision. None of these ever means "allowed": the SDK fails closed.
* **The gateway decided, and the action did not run** - subclasses of
  :class:`ActionNotExecuted`. These are raised only by ``raise_for_outcome()`` and
  ``execute()``; ``request_action()`` returns the decision as data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .models import ActionResult

__all__ = [
    "AgentPermitError",
    "ConfigurationError",
    "TransportError",
    "GatewayError",
    "RequestRejected",
    "AuthenticationError",
    "NotFoundError",
    "GatewayBusy",
    "ProtocolError",
    "IdempotencyKeyConflict",
    "ActionNotExecuted",
    "ActionDenied",
    "ApprovalRejected",
    "ApprovalExpired",
    "ApprovalPending",
    "ExecutionInProgress",
    "ActionCancelled",
    "ExecutionFailed",
]


class AgentPermitError(Exception):
    """Base class for every error raised by this SDK."""


class ConfigurationError(AgentPermitError, ValueError):
    """The SDK was used incorrectly (for example a missing or too-short idempotency key).

    Raised before anything is sent, so nothing is recorded by the gateway.
    """


class TransportError(AgentPermitError):
    """The gateway could not be reached, or the connection failed, after all retries.

    **The outcome is unknown.** The action may or may not have been recorded. Retry
    later with the *same* idempotency key: the gateway will either run it once or
    replay what already happened. Never treat this as permission to act.
    """

    def __init__(self, message: str, *, idempotency_key: str | None = None) -> None:
        super().__init__(message)
        self.idempotency_key = idempotency_key


class GatewayError(AgentPermitError):
    """The gateway (or the API gateway in front of it) answered with an HTTP error.

    Attributes mirror the gateway's RFC 7807 ``application/problem+json`` contract
    where it is present; a front door such as API Management may answer in its own
    shape, in which case only ``status_code`` and ``detail`` are reliable.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str | None = None,
        title: str | None = None,
        detail: str | None = None,
        trace_id: str | None = None,
        errors: Mapping[str, Any] | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.title = title
        self.detail = detail
        self.trace_id = trace_id
        self.errors = dict(errors) if errors else {}
        self.body = body


class RequestRejected(GatewayError):
    """HTTP 400: the request envelope was malformed and no decision was recorded."""


class AuthenticationError(GatewayError):
    """HTTP 401 or 403: the caller's token was missing, invalid or not permitted."""


class NotFoundError(GatewayError):
    """HTTP 404: no such action request."""


class GatewayBusy(GatewayError):
    """HTTP 408, 429 or 5xx after all retries. Safe to retry later with the same key."""

    def __init__(self, message: str, *, idempotency_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.idempotency_key = idempotency_key


class ProtocolError(AgentPermitError):
    """The gateway answered 2xx with something the SDK does not understand.

    Treated as "not allowed": an unrecognised answer is never permission.
    """


class IdempotencyKeyConflict(AgentPermitError):
    """The idempotency key already belongs to a request for a *different* action.

    The gateway compares a reused key by its parameters. Reusing a key for another
    action with the same parameters therefore replays the earlier request instead of
    evaluating the new one. The SDK refuses to present that replay as the answer to
    the action that was asked for. Nothing ran as a result of this call; use a key
    that identifies this action.
    """

    def __init__(
        self, message: str, *, idempotency_key: str, requested_action_id: str, recorded_action_id: str
    ) -> None:
        super().__init__(message)
        self.idempotency_key = idempotency_key
        self.requested_action_id = requested_action_id
        self.recorded_action_id = recorded_action_id


class ActionNotExecuted(AgentPermitError):
    """The gateway made a decision and the action did not run.

    ``result`` holds the full :class:`~agentpermit.models.ActionResult`.
    """

    def __init__(self, message: str, result: ActionResult) -> None:
        super().__init__(message)
        self.result = result

    @property
    def reason_code(self) -> str | None:
        return self.result.reason_code

    @property
    def reason(self) -> str | None:
        return self.result.reason


class ActionDenied(ActionNotExecuted):
    """The decision was DENY. Do not retry and do not try a variation.

    The gateway counts denials per agent and quarantines an agent that keeps probing a
    block (``AGENT_QUARANTINED``), so a retry loop around a denial takes the whole
    agent offline until an administrator lifts it.
    """


class ApprovalRejected(ActionNotExecuted):
    """A human approver declined the request."""


class ApprovalExpired(ActionNotExecuted):
    """The approval window closed before anyone decided."""


class ApprovalPending(ActionNotExecuted):
    """The request is still awaiting a human approver; nothing has run yet.

    Raised when a caller asks for a final answer before one exists - by
    ``raise_for_outcome()`` on a pending result, or by ``execute()`` when its wait
    runs out. Nothing has been lost: keep ``result.action_request_id`` (or the
    idempotency key) and check again later.
    """


class ExecutionInProgress(ActionNotExecuted):
    """The request was accepted and is still executing.

    Seen when a retry replays a request whose first attempt has not finished. Check
    again with the same idempotency key or ``get_status()``.
    """


class ActionCancelled(ActionNotExecuted):
    """The request was cancelled before it ran."""


class ExecutionFailed(ActionNotExecuted):
    """The action was allowed, but the target system refused or failed it.

    ``reason_code`` carries the target's own code (for example ``TARGET_CALL_FAILED``), or
    ``TARGET_NOT_CONNECTED`` when no system is connected for the action's target.
    """
