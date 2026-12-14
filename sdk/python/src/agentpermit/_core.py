"""Transport-independent core shared by the sync and async clients.

Everything here is pure: building the request, reading the response, deciding whether
to retry and how long to wait. The two clients only add the I/O.
"""

from __future__ import annotations

import email.utils
import json
import random
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import canonical
from ._version import __version__
from .errors import (
    AuthenticationError,
    ConfigurationError,
    GatewayBusy,
    GatewayError,
    NotFoundError,
    ProtocolError,
    RequestRejected,
)
from .idempotency import validate_idempotency_key

USER_AGENT = f"agentpermit-python/{__version__}"

REQUEST_PATH = "/api/actions/request"
STATUS_PATH = "/api/actions/{action_request_id}"
MCP_PATH = "/mcp"

_MAX_ID_LENGTH = 200  # schemas/ActionRequest.schema.json


@dataclass(frozen=True)
class RetryPolicy:
    """When and how the client retries a call that did not complete.

    Retrying is safe because every action request carries a caller-owned idempotency
    key and the retry reuses it: the gateway runs the action once and replays the
    result. Retries cover only failures where no decision came back - connection
    errors, timeouts and the listed HTTP statuses. A decision, including DENY, is an
    answer and is never retried.
    """

    #: Total attempts, including the first. ``1`` disables retries.
    max_attempts: int = 3
    backoff_base: float = 0.5
    backoff_max: float = 8.0
    retry_statuses: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ConfigurationError("RetryPolicy.max_attempts must be at least 1")
        if self.backoff_base < 0 or self.backoff_max < 0:
            raise ConfigurationError("RetryPolicy backoff values cannot be negative")

    def should_retry(self, status_code: int) -> bool:
        return status_code in self.retry_statuses

    def delay(self, attempts_made: int, retry_after: float | None = None, *, rng: Any = random) -> float:
        """Seconds to wait before the next attempt (exponential backoff, half jitter)."""
        if retry_after is not None:
            return max(0.0, min(retry_after, self.backoff_max))
        ceiling = min(self.backoff_max, self.backoff_base * (2 ** max(0, attempts_made - 1)))
        return float(rng.uniform(ceiling / 2, ceiling)) if ceiling > 0 else 0.0


@dataclass(frozen=True)
class PreparedRequest:
    """One HTTP exchange, ready to send (and to re-send unchanged on a retry)."""

    method: str
    url: str
    headers: dict[str, str]
    content: bytes | None = None
    idempotency_key: str | None = None
    expected_payload_hash: str | None = None
    correlation_id: str | None = None


def normalise_base_url(base_url: object) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ConfigurationError("base_url is required, for example https://YOUR_APIM.azure-api.net/agentpermit")
    url = base_url.strip().rstrip("/")
    if not url.lower().startswith(("http://", "https://")):
        raise ConfigurationError("base_url must start with http:// or https://")
    return url


def _require_id(name: str, value: object, *, minimum: int = 1) -> str:
    if not isinstance(value, str) or len(value.strip()) < minimum:
        raise ConfigurationError(f"{name} is required")
    text = value.strip()
    if len(text) > _MAX_ID_LENGTH:
        raise ConfigurationError(f"{name} must be at most {_MAX_ID_LENGTH} characters")
    return text


def _optional_id(name: str, value: object) -> str | None:
    if value is None:
        return None
    return _require_id(name, value)


def _correlation_id(value: object) -> str:
    if value is None:
        return str(uuid.uuid4())
    try:
        return str(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value)))
    except ValueError:
        raise ConfigurationError("correlation_id must be a UUID when supplied") from None


def build_headers(*, token: str | None, extra: Mapping[str, str] | None, has_body: bool) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if has_body:
        headers["Content-Type"] = "application/json"
    if extra:
        headers.update(extra)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def build_action_request(
    *,
    base_url: str,
    action_id: object,
    agent_id: object,
    parameters: object,
    idempotency_key: object,
    token: str | None,
    extra_headers: Mapping[str, str] | None,
    initiating_user_id: object = None,
    root_agent_id: object = None,
    correlation_id: object = None,
    business_context: object = None,
    delegation_chain: Sequence[Mapping[str, Any]] | None = None,
) -> PreparedRequest:
    """Validate the inputs and build the ``POST /api/actions/request`` exchange.

    Anything the gateway would answer with HTTP 400 is refused here instead, so a
    programming mistake never reaches the gateway as a malformed request.
    """
    action = _require_id("action_id", action_id, minimum=3)
    agent = _require_id("agent_id", agent_id)
    key = validate_idempotency_key(idempotency_key)
    if not isinstance(parameters, Mapping):
        raise ConfigurationError("parameters must be a mapping (a JSON object)")
    correlation = _correlation_id(correlation_id)

    try:
        parameters_json = canonical.dumps(parameters)
        expected_hash = canonical.payload_hash(parameters)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"parameters are not valid JSON: {exc}") from exc

    members: list[tuple[str, str]] = [
        ("actionId", canonical.dumps(action)),
        ("agentId", canonical.dumps(agent)),
        ("correlationId", canonical.dumps(correlation)),
        ("idempotencyKey", canonical.dumps(key)),
    ]
    root = _optional_id("root_agent_id", root_agent_id)
    if root is not None:
        members.append(("rootAgentId", canonical.dumps(root)))
    user = _optional_id("initiating_user_id", initiating_user_id)
    if user is not None:
        members.append(("initiatingUserId", canonical.dumps(user)))
    members.append(("parameters", parameters_json))
    if business_context is not None:
        if not isinstance(business_context, Mapping):
            raise ConfigurationError("business_context must be a mapping (a JSON object)")
        try:
            members.append(("businessContext", canonical.dumps(business_context)))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"business_context is not valid JSON: {exc}") from exc
    if delegation_chain is not None:
        steps = []
        for index, step in enumerate(delegation_chain, start=1):
            if not isinstance(step, Mapping) or not isinstance(step.get("agentId"), str):
                raise ConfigurationError("each delegation_chain step needs an 'agentId'")
            steps.append({"agentId": step["agentId"], "sequence": int(step.get("sequence", index))})
        members.append(("delegationChain", canonical.dumps(steps)))

    body = "{" + ",".join(f"{canonical.dumps(name)}:{value}" for name, value in members) + "}"
    return PreparedRequest(
        method="POST",
        url=base_url + REQUEST_PATH,
        headers=build_headers(token=token, extra=extra_headers, has_body=True),
        content=body.encode("utf-8"),
        idempotency_key=key,
        expected_payload_hash=expected_hash,
        correlation_id=correlation,
    )


def build_status_request(
    *, base_url: str, action_request_id: object, token: str | None, extra_headers: Mapping[str, str] | None
) -> PreparedRequest:
    try:
        request_id = str(
            action_request_id if isinstance(action_request_id, uuid.UUID) else uuid.UUID(str(action_request_id))
        )
    except ValueError:
        raise ConfigurationError("action_request_id must be the UUID the gateway returned") from None
    return PreparedRequest(
        method="GET",
        url=base_url + STATUS_PATH.format(action_request_id=request_id),
        headers=build_headers(token=token, extra=extra_headers, has_body=False),
    )


def build_mcp_request(
    *,
    base_url: str,
    method: str,
    params: Mapping[str, Any] | None,
    token: str | None,
    extra_headers: Mapping[str, str] | None,
) -> PreparedRequest:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = dict(params)
    return PreparedRequest(
        method="POST",
        url=base_url + MCP_PATH,
        headers=build_headers(token=token, extra=extra_headers, has_body=True),
        content=json.dumps(message, separators=(",", ":")).encode("utf-8"),
    )


def parse_retry_after(value: str | None, *, now: Callable[[], float] = time.time) -> float | None:
    """``Retry-After`` as seconds: either a number or an HTTP date."""
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - now())


def decode_json(content: bytes) -> Any:
    if not content:
        return None
    try:
        return json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def read_success(status_code: int, content: bytes) -> Any:
    """The JSON body of a 2xx response, or :class:`ProtocolError`."""
    payload = decode_json(content)
    if payload is None:
        raise ProtocolError(f"the gateway answered HTTP {status_code} without a JSON body")
    return payload


def error_from_response(status_code: int, content: bytes, *, idempotency_key: str | None = None) -> GatewayError:
    """Turn a non-2xx response into the matching exception.

    The gateway speaks RFC 7807 problem+json (``title``, ``detail``, ``code``,
    ``traceId``, ``errors``); API Management answers its own failures as
    ``{"statusCode": ..., "message": ...}``. Both are read; anything else falls back
    to the raw text.
    """
    payload = decode_json(content)
    code = title = detail = trace_id = None
    errors: Mapping[str, Any] | None = None
    if isinstance(payload, Mapping):
        code = payload.get("code") if isinstance(payload.get("code"), str) else None
        title = payload.get("title") if isinstance(payload.get("title"), str) else None
        raw_detail = payload.get("detail", payload.get("message"))
        detail = raw_detail if isinstance(raw_detail, str) else None
        trace_id = payload.get("traceId") if isinstance(payload.get("traceId"), str) else None
        errors = payload.get("errors") if isinstance(payload.get("errors"), Mapping) else None
    if detail is None and payload is None and content:
        detail = content[:500].decode("utf-8", errors="replace")

    summary = detail or title or "no detail given"
    label = f" [{code}]" if code else ""
    message = f"AgentPermit gateway returned HTTP {status_code}{label}: {summary}"
    kwargs: dict[str, Any] = dict(
        status_code=status_code,
        code=code,
        title=title,
        detail=detail,
        trace_id=trace_id,
        errors=errors,
        body=payload if payload is not None else content,
    )
    if status_code == 400:
        return RequestRejected(message, **kwargs)
    if status_code in (401, 403):
        return AuthenticationError(message, **kwargs)
    if status_code == 404:
        return NotFoundError(message, **kwargs)
    if status_code in (408, 429) or status_code >= 500:
        return GatewayBusy(message, idempotency_key=idempotency_key, **kwargs)
    return GatewayError(message, **kwargs)


def parse_mcp_result(payload: Any) -> Mapping[str, Any]:
    """The ``result`` of a JSON-RPC response, or an exception for its ``error``."""
    if not isinstance(payload, Mapping):
        raise ProtocolError("the gateway's MCP endpoint did not return a JSON-RPC object")
    error = payload.get("error")
    if isinstance(error, Mapping):
        raise GatewayError(
            f"AgentPermit MCP error {error.get('code')}: {error.get('message')}",
            status_code=200,
            code=str(error.get("code")),
            detail=str(error.get("message")),
            body=payload,
        )
    result = payload.get("result")
    if not isinstance(result, Mapping):
        raise ProtocolError("the gateway's MCP endpoint returned no result")
    return result


@dataclass
class Poller:
    """Paces status polling: a growing interval, capped, inside an overall deadline."""

    timeout: float
    interval: float = 2.0
    max_interval: float = 15.0
    growth: float = 1.5
    clock: Callable[[], float] = time.monotonic
    _deadline: float = field(init=False)
    _next: float = field(init=False)

    def __post_init__(self) -> None:
        if self.timeout < 0:
            raise ConfigurationError("timeout cannot be negative")
        if self.interval <= 0 or self.max_interval <= 0:
            raise ConfigurationError("poll intervals must be positive")
        self._deadline = self.clock() + self.timeout
        self._next = min(self.interval, self.max_interval)

    def next_delay(self) -> float | None:
        """Seconds to sleep before the next poll, or ``None`` once the deadline has passed."""
        remaining = self._deadline - self.clock()
        if remaining <= 0:
            return None
        delay = min(self._next, remaining)
        self._next = min(self.max_interval, self._next * self.growth)
        return delay
