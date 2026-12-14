"""An in-memory stand-in for the AgentPermit gateway.

.. warning::

   This is a **test double**. It enforces nothing and protects nothing. It exists so
   an agent's handling of ALLOW / REQUIRE_APPROVAL / DENY can be unit-tested, and the
   examples run, without a deployed gateway. Never put it between an agent and a real
   system.

It mirrors the gateway's wire contract - the same paths, field names, status codes,
reason codes, idempotency behaviour, approval lifecycle and receipt chain - closely
enough that the SDK's contract tests run unchanged against both this and the real
gateway (``tests/contract``). Like the gateway, it starts with the whole action
catalogue registered (every domain; see :mod:`agentpermit.testing.catalog`) and rules
for refunds only. Where it deliberately does less, it says so:

* windowed aggregate conditions (limits over time) are rejected when a policy is set;
* receipts are hash-chained but never signed;
* identity is a token-to-agent table, not Entra;
* there are no target systems to connect: an allowed action with no executor of its
  own is recorded as run, the way the gateway's sandbox adapter does it. On a real
  gateway an action only runs once its target system is connected.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .. import canonical
from ..client import AgentPermitClient, AsyncAgentPermitClient
from ..models import _parse_datetime
from . import catalog

__all__ = ["FakeGateway", "Execution", "TargetFailure", "RecordedCall", "REFUND_ACTION", "BASELINE_POLICY"]

#: ``config/first-action.json`` - the action the gateway's own quickstart uses.
REFUND_ACTION: dict[str, Any] = {
    "actionId": "Refund.Issue",
    "displayName": "Issue Refund",
    "domain": "CustomerService",
    "risk": "Financial",
    "consequenceTier": "HIGH",
    "targetSystem": "REFUND_SIMULATOR",
    "requestSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["customerId", "amount", "currency", "reason"],
        "properties": {
            "customerId": {"type": "string", "minLength": 1, "maxLength": 100},
            "amount": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000000},
            "currency": {"type": "string", "const": "AED"},
            "reason": {"type": "string", "minLength": 3, "maxLength": 1000},
        },
    },
}

#: ``policies/refund-baseline.snapshot.json`` - the gateway's seeded policy.
BASELINE_POLICY: dict[str, Any] = {
    "policyCode": "Refund.Issue.AmountThreshold",
    "version": "2.0.0",
    "hash": None,
    "publisher": "seed",
    "defaultDecision": "DENY",
    "rules": [
        {
            "id": "refund-allow-below-250",
            "name": "Auto-approve small refunds",
            "priority": 10,
            "actionId": "Refund.Issue",
            "conditions": [{"field": "amount", "operator": "lessThan", "value": 250}],
            "decision": "ALLOW",
            "reason": "Amount is below the 250 auto-approve threshold.",
        },
        {
            "id": "refund-approval-250-2000",
            "name": "Approval band",
            "priority": 20,
            "actionId": "Refund.Issue",
            "conditions": [
                {"field": "amount", "operator": "greaterThanOrEqual", "value": 250},
                {"field": "amount", "operator": "lessThanOrEqual", "value": 2000},
            ],
            "decision": "REQUIRE_APPROVAL",
            "approverRoles": ["RefundApprover"],
            "reason": "Amount is within the approval band (250-2000); approval required.",
        },
        {
            "id": "refund-deny-above-2000",
            "name": "Deny large refunds",
            "priority": 30,
            "actionId": "Refund.Issue",
            "conditions": [{"field": "amount", "operator": "greaterThan", "value": 2000}],
            "decision": "DENY",
            "reason": "Amount exceeds the 2000 maximum; denied.",
        },
    ],
}

_GUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
_ROUTE_STATUS = re.compile(rf"^/api/actions/({_GUID})$")
_ROUTE_APPROVAL = re.compile(rf"^/api/approvals/({_GUID})(?:/(approve|reject))?$")
_ROUTE_AGENT = re.compile(r"^/api/admin/agents/([^/]+)$")
_INT = re.compile(r"^-?\d+$")

_SAFETY_CODES = {"SYSTEM_FROZEN", "CIRCUIT_BREAKER", "AGENT_QUARANTINED"}
_HIGH_TIERS = {"HIGH", "CRITICAL"}
_DECISIONS = {"ALLOW", "DENY", "REQUIRE_APPROVAL"}
_OPERATORS = {
    "equals",
    "notEquals",
    "greaterThan",
    "greaterThanOrEqual",
    "lessThan",
    "lessThanOrEqual",
    "in",
    "notIn",
    "exists",
}
_MAX_REQUIRED_APPROVALS = 5


class _Num:
    """A JSON number that remembers the text it arrived as (the payload hash needs it)."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text

    def decimal(self) -> Decimal | None:
        try:
            return Decimal(self.text)
        except InvalidOperation:
            return None

    def plain(self) -> int | float:
        return int(self.text) if _INT.match(self.text) else float(self.text)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _loads_raw(text: str) -> Any:
    return json.loads(text, parse_int=_Num, parse_float=_Num, parse_constant=_reject_constant)


def _canon(value: Any, out: list[str]) -> None:
    """``CanonicalJson.Serialize`` over a raw-number tree."""
    if isinstance(value, _Num):
        out.append(value.text)
    elif isinstance(value, dict):
        out.append("{")
        for index, key in enumerate(sorted(value, key=canonical._utf16_key)):
            if index:
                out.append(",")
            out.append(canonical._string_text(key))
            out.append(":")
            _canon(value[key], out)
        out.append("}")
    elif isinstance(value, list):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _canon(item, out)
        out.append("]")
    elif isinstance(value, str):
        out.append(canonical._string_text(value))
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    else:
        out.append("null")


def _canonical_text(value: Any) -> str:
    out: list[str] = []
    _canon(value, out)
    return "".join(out)


def _plain(value: Any) -> Any:
    if isinstance(value, _Num):
        return value.plain()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _kind(value: Any) -> str:
    if isinstance(value, _Num):
        return "Number"
    if isinstance(value, dict):
        return "Object"
    if isinstance(value, list):
        return "Array"
    if isinstance(value, str):
        return "String"
    if value is True:
        return "True"
    if value is False:
        return "False"
    return "Null"


def _matches_type(expected: str, value: Any) -> bool:
    kind = _kind(value)
    return {
        "object": kind == "Object",
        "array": kind == "Array",
        "string": kind == "String",
        "number": kind == "Number",
        "integer": kind == "Number",
        "boolean": kind in ("True", "False"),
        "null": kind == "Null",
    }.get(expected, True)


def _raw_literal(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _validate(schema: Mapping[str, Any], instance: Any, path: str, errors: list[str]) -> None:
    """``Registry/SimpleSchemaValidator.cs``: the keywords the action schemas use."""
    expected = schema.get("type")
    if isinstance(expected, str) and not _matches_type(expected, instance):
        errors.append(f"{path}: expected type '{expected}' but got '{_kind(instance)}'.")
        return

    if isinstance(instance, dict):
        properties = schema.get("properties") if isinstance(schema.get("properties"), Mapping) else None
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in instance:
                    errors.append(f"{path}: missing required property '{name}'.")
        additional_allowed = schema.get("additionalProperties") is not False
        for name, member in instance.items():
            if properties is not None and name in properties:
                _validate(properties[name], member, f"{path}.{name}", errors)
            elif not additional_allowed:
                errors.append(f"{path}: additional property '{name}' is not allowed.")
    elif isinstance(instance, str):
        if isinstance(schema.get("minLength"), int) and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}.")
        if isinstance(schema.get("maxLength"), int) and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}.")
    elif isinstance(instance, _Num):
        number = instance.decimal()
        if number is not None:
            for keyword, label in (
                ("minimum", "number below minimum"),
                ("maximum", "number above maximum"),
                ("exclusiveMinimum", "number must be greater than"),
            ):
                bound = schema.get(keyword)
                if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                    limit = Decimal(str(bound))
                    broken = (
                        number < limit
                        if keyword == "minimum"
                        else number > limit
                        if keyword == "maximum"
                        else number <= limit
                    )
                    if broken:
                        errors.append(f"{path}: {label} {bound}.")

    if "const" in schema:
        constant = schema["const"]
        same = (
            isinstance(instance, _Num)
            and not isinstance(constant, bool)
            and isinstance(constant, (int, float))
            and instance.text == _raw_literal(constant)
        ) or (not isinstance(instance, _Num) and type(instance) is type(constant) and instance == constant)
        if not same:
            errors.append(f"{path}: value must equal const {_raw_literal(constant)}.")


def _as_decimal(value: Any) -> Decimal | None:
    number: Decimal | None = None
    if isinstance(value, _Num):
        number = value.decimal()
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        number = Decimal(str(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation:
            return None
    return number if number is not None and number.is_finite() else None


def _as_text(value: Any) -> str:
    if isinstance(value, _Num):
        return value.text
    if isinstance(value, str):
        return value
    if value is True:
        return "True"
    if value is False:
        return "False"
    return json.dumps(_plain(value), separators=(",", ":"))


def _equal(a: Any, b: Any) -> bool:
    da, db = _as_decimal(a), _as_decimal(b)
    if da is not None and db is not None:
        return da == db
    if isinstance(a, bool) and isinstance(b, bool):
        return a == b
    return _as_text(a).lower() == _as_text(b).lower()


def _compare(a: Any, b: Any) -> int:
    da, db = _as_decimal(a), _as_decimal(b)
    if da is not None and db is not None:
        return (da > db) - (da < db)
    ta, tb = _as_text(a), _as_text(b)
    return (ta > tb) - (ta < tb)


def _condition_matches(field_value: Any, present: bool, operator: str, value: Any) -> bool:
    """``Policies/PolicyConditionEvaluator.cs`` (without date comparison)."""
    if operator == "exists":
        return present == (value is not False)
    if operator == "in":
        return present and isinstance(value, list) and any(_equal(field_value, item) for item in value)
    if operator == "notIn":
        return not present or not (isinstance(value, list) and any(_equal(field_value, item) for item in value))
    if not present:
        return False
    if operator == "equals":
        return _equal(field_value, value)
    if operator == "notEquals":
        return not _equal(field_value, value)
    if operator == "greaterThan":
        return _compare(field_value, value) > 0
    if operator == "greaterThanOrEqual":
        return _compare(field_value, value) >= 0
    if operator == "lessThan":
        return _compare(field_value, value) < 0
    if operator == "lessThanOrEqual":
        return _compare(field_value, value) <= 0
    return False


@dataclass
class Execution:
    """What an action executor returns: the target's id for the thing it did, and its result."""

    target_resource_id: str | None = None
    result: Any = None


class TargetFailure(Exception):
    """Raise from an executor to model a target system refusing an allowed action."""

    def __init__(
        self, code: str = "TARGET_CALL_FAILED", message: str = "The target system rejected the action."
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Executor = Callable[[str, dict[str, Any]], "Execution | Mapping[str, Any] | None"]


@dataclass
class RecordedCall:
    """One HTTP exchange the fake received (for assertions in tests)."""

    method: str
    path: str
    headers: dict[str, str]
    #: The request body parsed as JSON (``None`` when empty or not JSON).
    body: Any
    #: The response status; ``-1`` when a transport fault was injected instead.
    status: int = 0
    #: The request body exactly as it arrived.
    raw_body: bytes = b""


@dataclass
class _Agent:
    agent_id: str
    display_name: str
    enabled: bool = True
    posture: str | None = None
    owner: str | None = None


@dataclass
class _Request:
    id: str
    correlation_id: str
    idempotency_key: str
    agent_id: str
    action_id: str
    payload: Any
    payload_hash: str
    status: str
    created: str
    updated: str
    root_agent_id: str | None = None
    initiating_user_id: str | None = None
    decision: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Approval:
    id: str
    request_id: str
    payload_hash: str
    requested: str
    expires_at: float
    status: str = "Pending"
    approver_role: str | None = None
    required_approvals: int = 1
    approver_id: str | None = None
    decisions: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass
class _Fault:
    remaining: int
    status: int | None
    exception: Exception | None
    after_processing: bool
    retry_after: str | None


class FakeGateway:
    """An in-memory AgentPermit gateway for tests and local examples.

    Typical use in a test::

        gateway = FakeGateway(agents=["refund-agent"])
        permit = gateway.client("refund-agent")

        result = permit.request_action("Refund.Issue", {...amount 750...}, idempotency_key="order-1-refund")
        assert result.pending_approval
        gateway.approve(result)                     # what an approver does in the console
        assert permit.wait_for_outcome(result).executed

    By default it starts the way a fresh gateway does: every action of the catalogue is
    registered (banking, healthcare, HR, finance and the other domains, see
    :mod:`agentpermit.testing.catalog`), and the only rules are the seeded refund ones:
    below 250 is allowed, 250 to 2000 needs approval, above 2000 is denied. Any other
    action is denied until it has a rule. Pass ``policy=catalog.sample_policy()`` for
    rules that cover every domain, ``actions=...`` to register fewer or other actions,
    or use :meth:`register_action` and :meth:`set_policy` afterwards.
    """

    def __init__(
        self,
        *,
        agents: Iterable[str] = (),
        policy: Mapping[str, Any] | None = None,
        actions: Iterable[Mapping[str, Any]] | None = None,
        tokens: Mapping[str, str] | None = None,
        base_path: str = "",
        approval_expiry_seconds: float = 24 * 3600,
        deny_breaker_max: int = 25,
        deny_breaker_window_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._base_path = base_path.rstrip("/")
        self._tokens = dict(tokens) if tokens else None
        self._approval_expiry = approval_expiry_seconds
        self._deny_max = deny_breaker_max
        self._deny_window = deny_breaker_window_seconds

        self._agents: dict[str, _Agent] = {}
        self._actions: dict[str, dict[str, Any]] = {}
        self._executors: dict[str, Executor] = {}
        self._requests: dict[str, _Request] = {}
        self._by_key: dict[tuple[str, str], str] = {}
        self._approvals: dict[str, _Approval] = {}
        self._receipts: list[dict[str, Any]] = []
        self._denials: dict[str, list[float]] = {}
        self._quarantined: dict[str, str] = {}
        self._frozen: str | None = None
        self._faults: list[_Fault] = []
        self._refund_sequence = 0
        self._policy: dict[str, Any] = {}

        #: Every HTTP exchange received, oldest first.
        self.calls: list[RecordedCall] = []
        #: ``(action_id, parameters)`` for every action that actually ran.
        self.executions: list[tuple[str, dict[str, Any]]] = []

        self.set_policy(policy if policy is not None else BASELINE_POLICY)
        # register_action takes its own copy, so the packaged definitions can be read in place.
        for definition in actions if actions is not None else catalog._all():
            self.register_action(definition)
        for agent_id in agents:
            self.register_agent(agent_id)

    # ------------------------------------------------------------------ configuration

    def register_agent(
        self,
        agent_id: str,
        *,
        display_name: str | None = None,
        enabled: bool = True,
        enforcement_posture: str | None = None,
        owner: str | None = None,
    ) -> None:
        """Register an agent, as an administrator would. Unregistered agents are denied."""
        with self._lock:
            self._agents[agent_id.lower()] = _Agent(
                agent_id, display_name or agent_id, enabled, enforcement_posture, owner
            )

    def register_action(self, definition: Mapping[str, Any], executor: Executor | None = None) -> None:
        """Add a governed action (the shape of the files under ``config/catalog``).

        ``executor(action_id, parameters)`` stands in for the target system. Return an
        :class:`Execution`, a mapping (used as the result), or ``None``; raise
        :class:`TargetFailure` to model the target refusing the action. Without an
        executor an allowed action gets a sandbox result: recorded as run, nothing called.
        Registering an id that already exists replaces its definition.
        """
        action_id = definition.get("actionId")
        if not isinstance(action_id, str) or not action_id:
            raise ValueError("an action definition needs an 'actionId'")
        with self._lock:
            self._actions[action_id.lower()] = json.loads(json.dumps(dict(definition)))
            if executor is not None:
                self._executors[action_id.lower()] = executor

    def set_policy(self, snapshot: Mapping[str, Any]) -> None:
        """Replace the active policy (the shape of ``policies/*.snapshot.json``).

        This is the direct route, like a snapshot the gateway loads at startup: only
        what the test double cannot evaluate is refused. ``POST /api/policies/publish``
        applies the gateway's publishing checks first.
        """
        for rule in snapshot.get("rules") or []:
            for condition in rule.get("conditions") or []:
                if condition.get("aggregate") is not None:
                    raise ValueError(
                        "windowed aggregate conditions (limits over time) are not supported by the test "
                        "double; test those against a real gateway"
                    )
        with self._lock:
            self._policy = json.loads(json.dumps(dict(snapshot)))

    def freeze(self, reason: str = "System is frozen (kill switch engaged).") -> None:
        """Engage the global kill switch: every request is denied ``SYSTEM_FROZEN``."""
        with self._lock:
            self._frozen = reason

    def unfreeze(self) -> None:
        with self._lock:
            self._frozen = None

    def quarantine(self, agent_id: str, reason: str = "Quarantined by an administrator.") -> None:
        with self._lock:
            self._quarantined[agent_id.lower()] = reason

    def lift_quarantine(self, agent_id: str) -> None:
        with self._lock:
            self._quarantined.pop(agent_id.lower(), None)
            self._denials.pop(agent_id.lower(), None)

    def is_quarantined(self, agent_id: str) -> bool:
        with self._lock:
            return agent_id.lower() in self._quarantined

    def fail_next(
        self,
        count: int = 1,
        *,
        status: int | None = 503,
        exception: Exception | None = None,
        after_processing: bool = False,
        retry_after: str | None = None,
    ) -> None:
        """Make the next ``count`` HTTP exchanges fail, to test retries.

        With ``after_processing=True`` the request is handled first and the *answer* is
        lost - the case that matters most: the action may have run, and only the
        idempotency key stops a retry from running it again.
        """
        with self._lock:
            self._faults.append(_Fault(count, None if exception else status, exception, after_processing, retry_after))

    # ------------------------------------------------------------------ what a person does

    def pending_approvals(self) -> list[dict[str, Any]]:
        """Approvals waiting for a decision (the console's "Things needing you")."""
        with self._lock:
            return [self._approval_summary(a) for a in self._approvals.values() if a.status == "Pending"]

    def approve(
        self, target: Any, *, approver: str = "approver@example.com", comment: str | None = None
    ) -> dict[str, Any]:
        """Approve a pending request, as a human approver would.

        ``target`` is an ``ActionResult``, an approval request id or an action request id.
        Returns the gateway's approval response (``outcome`` is ``Executed`` on success).
        """
        with self._lock:
            status, body = self._decide(
                self._approval_id_for(target), "approve", {"approverId": approver, "comment": comment}
            )
            return {"httpStatus": status, **body}

    def reject(
        self, target: Any, *, approver: str = "approver@example.com", comment: str | None = None
    ) -> dict[str, Any]:
        """Decline a pending request, as a human approver would."""
        with self._lock:
            status, body = self._decide(
                self._approval_id_for(target), "reject", {"approverId": approver, "comment": comment}
            )
            return {"httpStatus": status, **body}

    def expire_approvals(self) -> None:
        """Move the clock past every pending approval's deadline."""
        with self._lock:
            for approval in self._approvals.values():
                if approval.status == "Pending":
                    approval.expires_at = self._clock() - 1

    @property
    def receipts(self) -> list[dict[str, Any]]:
        """The receipt chain, oldest first."""
        with self._lock:
            return [dict(r) for r in self._receipts]

    # ------------------------------------------------------------------ clients

    @property
    def base_url(self) -> str:
        return "http://agentpermit.test" + self._base_path

    def transport(self) -> httpx.MockTransport:
        """An httpx transport backed by this gateway (works for sync and async clients)."""
        return httpx.MockTransport(self._handle_httpx)

    def client(self, agent_id: str, **kwargs: Any) -> AgentPermitClient:
        """A blocking client wired to this gateway."""
        return AgentPermitClient(self.base_url, agent_id=agent_id, transport=self.transport(), **kwargs)

    def async_client(self, agent_id: str, **kwargs: Any) -> AsyncAgentPermitClient:
        """An asyncio client wired to this gateway."""
        return AsyncAgentPermitClient(self.base_url, agent_id=agent_id, transport=self.transport(), **kwargs)

    def _handle_httpx(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self.handle(request.method, request.url.path, dict(request.headers), request.content)
        return httpx.Response(status, headers=headers, content=body)

    # ------------------------------------------------------------------ HTTP surface

    def handle(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        """Handle one HTTP exchange. Raises the injected exception for transport faults."""
        with self._lock:
            lowered = {k.lower(): v for k, v in headers.items()}
            call = RecordedCall(method.upper(), path, lowered, _try_json(body), raw_body=bytes(body))
            self.calls.append(call)

            fault = self._next_fault()
            if fault is not None and not fault.after_processing:
                return self._fault_response(fault, call)

            status, response_headers, payload = self._route(call, body)
            if fault is not None:
                return self._fault_response(fault, call)
            call.status = status
            return status, response_headers, payload

    def _next_fault(self) -> _Fault | None:
        while self._faults:
            fault = self._faults[0]
            if fault.remaining <= 0:
                self._faults.pop(0)
                continue
            fault.remaining -= 1
            return fault
        return None

    def _fault_response(self, fault: _Fault, call: RecordedCall) -> tuple[int, dict[str, str], bytes]:
        if fault.exception is not None:
            call.status = -1
            raise fault.exception
        status = fault.status or 503
        call.status = status
        headers = {"Content-Type": "application/problem+json"}
        if fault.retry_after is not None:
            headers["Retry-After"] = fault.retry_after
        return status, headers, _dump(_problem(status, "UNEXPECTED", "Something went wrong", "Injected failure."))

    def _route(self, call: RecordedCall, body: bytes) -> tuple[int, dict[str, str], bytes]:
        path = call.path
        if self._base_path:
            if not path.startswith(self._base_path + "/") and path != self._base_path:
                return _json(404, _problem(404, "NOT_FOUND", "Not found", "No such route."), problem=True)
            path = path[len(self._base_path) :] or "/"
        method = call.method

        if path == "/health/live" and method == "GET":
            return 200, {"Content-Type": "text/plain"}, b"Healthy"

        if path == "/mcp":
            if method == "GET":
                return 405, {"Allow": "POST"}, b""
            if method == "POST":
                denied = self._authenticate(call)
                return denied if denied is not None else self._mcp(call, body)

        if path == "/api/actions/request" and method == "POST":
            denied = self._authenticate(call)
            if denied is not None:
                return denied
            return self._request_action(call, body)

        match = _ROUTE_STATUS.match(path)
        if match and method == "GET":
            denied = self._authenticate(call)
            if denied is not None:
                return denied
            request = self._requests.get(match.group(1).lower())
            if request is None:
                return _json(
                    404,
                    _problem(404, "NOT_FOUND", "Action request not found", "Action request not found"),
                    problem=True,
                )
            return _json(200, self._status_body(request), extra={"X-Correlation-Id": request.correlation_id})

        match = _ROUTE_AGENT.match(path)
        if match and method == "PUT":
            payload = _try_json(body)
            if not isinstance(payload, dict) or not str(payload.get("displayName") or "").strip():
                return _json(
                    400,
                    _problem(
                        400,
                        "VALIDATION",
                        "Check your details",
                        "A display name is required.",
                        {"displayName": ["A display name is required."]},
                    ),
                    problem=True,
                )
            agent_id = match.group(1)
            self.register_agent(
                agent_id,
                display_name=str(payload["displayName"]),
                enabled=payload.get("enabled", True) is not False,
                enforcement_posture=payload.get("enforcementPosture"),
                owner=payload.get("owner"),
            )
            return _json(200, {**payload, "agentId": agent_id})

        if path == "/api/policies/active" and method == "GET":
            return _json(200, self._active_policy())

        if path == "/api/policies/publish" and method == "POST":
            return self._publish_policy(call, _try_json(body))

        if path == "/api/approvals/pending" and method == "GET":
            return _json(200, [self._approval_summary(a) for a in self._approvals.values() if a.status == "Pending"])

        match = _ROUTE_APPROVAL.match(path)
        if match:
            approval_id, verb = match.group(1).lower(), match.group(2)
            if verb is None and method == "GET":
                approval = self._approvals.get(approval_id)
                if approval is None:
                    return _json(
                        404,
                        _problem(404, "NOT_FOUND", "Approval not found", "No approval request exists with that id."),
                        problem=True,
                    )
                return _json(200, self._approval_summary(approval))
            if verb is not None and method == "POST":
                payload = _try_json(body)
                status, response = self._decide(approval_id, verb, payload if isinstance(payload, dict) else {})
                return _json(status, response)

        return _json(404, _problem(404, "NOT_FOUND", "Not found", "No such route."), problem=True)

    # ------------------------------------------------------------------ identity

    def _authenticate(self, call: RecordedCall) -> tuple[int, dict[str, str], bytes] | None:
        """In token mode, play API Management: no valid bearer token, no entry."""
        if self._tokens is None:
            return None
        authorization = call.headers.get("authorization", "")
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if token not in self._tokens:
            return _json(401, {"statusCode": 401, "message": "Access denied due to missing or invalid token."})
        return None

    def _token_agent(self, call: RecordedCall) -> str | None:
        if self._tokens is None:
            return None
        return self._tokens.get(call.headers.get("authorization", "")[7:].strip())

    # ------------------------------------------------------------------ the pipeline

    def _request_action(self, call: RecordedCall, body: bytes) -> tuple[int, dict[str, str], bytes]:
        try:
            dto = _loads_raw(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            dto = None
        if not isinstance(dto, dict):
            return _json(
                400,
                _problem(
                    400,
                    "BAD_REQUEST",
                    "Bad request",
                    "The request could not be read. Please check the format and try again.",
                ),
                problem=True,
            )
        try:
            response = self._process(dto, self._token_agent(call))
        except _Invalid as exc:
            return _json(400, _problem(400, "VALIDATION", "Invalid action request", str(exc)), problem=True)
        return _json(200, response, extra={"X-Correlation-Id": response["correlationId"]})

    def _process(self, dto: dict[str, Any], token_agent: str | None) -> dict[str, Any]:
        action_id = dto.get("actionId")
        body_agent = dto.get("agentId")
        key = dto.get("idempotencyKey")
        parameters = dto.get("parameters")

        if not isinstance(action_id, str) or not action_id.strip():
            raise _Invalid("actionId is required.")
        if not isinstance(body_agent, str) or not body_agent.strip():
            raise _Invalid("agentId is required.")
        if not isinstance(key, str) or len(key.strip()) < 8:
            raise _Invalid("idempotencyKey is required and must be at least 8 characters.")
        key = key.strip()
        if not isinstance(parameters, dict):
            raise _Invalid("parameters must be a JSON object.")
        correlation = dto.get("correlationId")
        if correlation is None or (isinstance(correlation, str) and not correlation.strip()):
            correlation_id = str(uuid.uuid4())
        else:
            try:
                correlation_id = str(uuid.UUID(str(correlation)))
            except ValueError:
                raise _Invalid("correlationId must be a valid UUID when supplied.") from None

        payload_hash = canonical.hash_text(_canonical_text(parameters))
        context = _Context(dto, action_id, key, parameters, payload_hash, correlation_id)

        # -- resolve the agent from the authenticated identity, never the body alone --
        if token_agent is not None:
            agent = self._find_agent(token_agent)
            if agent is None:
                return self._deny(
                    context,
                    "AGENT_NOT_REGISTERED",
                    f"Authenticated identity '{token_agent}' is not bound to a registered agent.",
                )
            if body_agent.strip().lower() != agent.agent_id.lower():
                self._record_denial(agent.agent_id, "AGENT_IDENTITY_MISMATCH")
                return self._deny(
                    context,
                    "AGENT_IDENTITY_MISMATCH",
                    f"Body agentId '{body_agent}' does not match the resolved agent identity.",
                )
        else:
            agent = self._find_agent(body_agent)
            if agent is None:
                return self._deny(context, "AGENT_NOT_REGISTERED", f"Agent '{body_agent}' is not registered.")
        agent_id = agent.agent_id

        # -- idempotency, scoped to the resolved agent --
        existing_id = self._by_key.get((agent_id.lower(), key))
        if existing_id is not None:
            existing = self._requests[existing_id]
            if existing.payload_hash == payload_hash:
                return self._replay(existing)
            self._record_denial(agent_id, "IDEMPOTENCY_PAYLOAD_MISMATCH")
            return self._response(
                existing,
                existing.correlation_id,
                "DENY",
                existing.status,
                "Gateway.Idempotency",
                "1.0.0",
                "IDEMPOTENCY_PAYLOAD_MISMATCH",
                "This idempotency key was already used with a different payload.",
            )

        # -- always-on safety gate --
        safety = self._safety_check(agent_id)
        if safety is not None:
            return self._deny(context, safety[0], safety[1], agent_id)

        action = self._actions.get(action_id.strip().lower())
        if action is None:
            return self._deny(context, "UNKNOWN_ACTION", f"Action '{action_id}' is not registered.", agent_id)

        errors: list[str] = []
        schema = action.get("requestSchema")
        if isinstance(schema, dict):
            _validate(schema, parameters, "$", errors)
        if errors:
            return self._deny(context, "INVALID_PARAMETERS", "; ".join(errors), agent_id)

        computed = self._evaluate(action, context, agent_id)
        decision, mode, note = self._apply_posture(computed["decision"], agent, action)
        downgraded = decision != computed["decision"]

        now = self._now()
        initial = {"ALLOW": "EXECUTION_PENDING", "REQUIRE_APPROVAL": "AWAITING_APPROVAL"}.get(decision, "DENIED")
        request = _Request(
            id=str(uuid.uuid4()),
            correlation_id=correlation_id,
            idempotency_key=key,
            agent_id=agent_id,
            action_id=action_id,
            payload=parameters,
            payload_hash=payload_hash,
            status=initial,
            created=now,
            updated=now,
            root_agent_id=_opt_str(dto.get("rootAgentId")),
            initiating_user_id=_opt_str(dto.get("initiatingUserId")),
            decision={
                "decision": decision,
                "policyCode": computed["policyCode"],
                "policyVersion": computed["policyVersion"],
                "reason": f"{computed['reason']} [{mode}: {note}]" if downgraded else computed["reason"],
            },
        )
        self._requests[request.id] = request
        self._by_key[(agent_id.lower(), key)] = request.id
        if decision == "DENY":
            self._record_denial(agent_id, computed["reasonCode"])

        effective = {"mode": mode, "computed": computed["decision"] if downgraded else None}
        if decision == "ALLOW":
            return self._allow(request, computed, effective, note if downgraded else computed["reason"])
        if decision == "REQUIRE_APPROVAL":
            approval = _Approval(
                id=str(uuid.uuid4()),
                request_id=request.id,
                payload_hash=payload_hash,
                requested=now,
                expires_at=self._clock() + self._approval_expiry,
                approver_role=(computed.get("approverRoles") or [None])[0],
                required_approvals=max(1, int(computed.get("requiredApprovals") or 1)),
            )
            self._approvals[approval.id] = approval
            response = self._response(
                request,
                correlation_id,
                "REQUIRE_APPROVAL",
                "AWAITING_APPROVAL",
                computed["policyCode"],
                computed["policyVersion"],
                computed["reasonCode"],
                computed["reason"],
                effective=effective,
            )
            response["approvalRequestId"] = approval.id
            self._attach_decision_receipt(
                response, request, "REQUIRE_APPROVAL", computed["policyVersion"], computed["reasonCode"]
            )
            return response

        response = self._response(
            request,
            correlation_id,
            "DENY",
            "DENIED",
            computed["policyCode"],
            computed["policyVersion"],
            computed["reasonCode"],
            computed["reason"],
            effective=effective,
        )
        self._attach_decision_receipt(response, request, "DENY", computed["policyVersion"], computed["reasonCode"])
        return response

    def _find_agent(self, agent_id: str) -> _Agent | None:
        agent = self._agents.get(agent_id.strip().lower())
        return agent if agent is not None and agent.enabled else None

    def _safety_check(self, agent_id: str) -> tuple[str, str] | None:
        if self._frozen is not None:
            return "SYSTEM_FROZEN", self._frozen
        key = agent_id.lower()
        if key in self._quarantined:
            return "AGENT_QUARANTINED", f"Agent '{agent_id}' is quarantined: {self._quarantined[key]}"
        if self._deny_max > 0:
            since = self._clock() - self._deny_window
            recent = [t for t in self._denials.get(key, []) if t >= since]
            self._denials[key] = recent
            if len(recent) >= self._deny_max:
                reason = (
                    f"Deny-velocity breaker: agent '{agent_id}' was denied {len(recent)} time(s) in the last "
                    f"{int(self._deny_window)}s (limit {self._deny_max})."
                )
                self._quarantined[key] = reason
                return "AGENT_QUARANTINED", reason + " Agent quarantined until an admin lifts it."
        return None

    def _record_denial(self, agent_id: str, reason_code: str) -> None:
        if reason_code in _SAFETY_CODES:
            return
        self._denials.setdefault(agent_id.lower(), []).append(self._clock())

    def _active_policy(self) -> dict[str, Any]:
        """``GET /api/policies/active``: the snapshot in force, every rule field included."""
        policy = self._policy
        rules = [
            {
                "id": rule.get("id"),
                "name": rule.get("name"),
                "priority": rule.get("priority", 0),
                "actionId": rule.get("actionId"),
                "decision": rule.get("decision"),
                "approverRoles": rule.get("approverRoles") or [],
                "requiredApprovals": rule.get("requiredApprovals"),
                "description": rule.get("description"),
                "reason": rule.get("reason"),
                "conditions": [
                    {
                        "field": condition.get("field"),
                        "operator": condition.get("operator"),
                        "value": condition.get("value"),
                        "aggregate": condition.get("aggregate"),
                    }
                    for condition in rule.get("conditions") or []
                ],
            }
            for rule in sorted(policy.get("rules") or [], key=lambda rule: rule.get("priority", 0))
        ]
        default = policy.get("defaultDecision") or "DENY"
        # The hash covers what the rules say, not how they were spelled: publishing back
        # exactly what this endpoint reports leaves it unchanged.
        content = {"policyCode": policy.get("policyCode", ""), "defaultDecision": default, "rules": rules}
        return {
            "policyCode": policy.get("policyCode", ""),
            "version": policy.get("version", ""),
            "hash": canonical.hash_text(canonical.canonicalize(_without_nulls(content))),
            "signed": False,
            "signatureAlgorithm": None,
            "signingKeyId": None,
            "publishedAtUtc": policy.get("publishedAtUtc"),
            "publisher": policy.get("publisher"),
            "effectiveFrom": policy.get("effectiveFrom"),
            "effectiveTo": policy.get("effectiveTo"),
            "defaultDecision": default,
            "ruleCount": len(rules),
            "requireSecondApprover": False,
            "rules": rules,
        }

    def _publish_policy(self, call: RecordedCall, authored: Any) -> tuple[int, dict[str, str], bytes]:
        """``POST /api/policies/publish``: check an authored snapshot, then make it the active one."""
        problem = _policy_problem(authored)
        if problem is None:
            try:
                self.set_policy(authored)
            except ValueError as error:
                problem = str(error)
        if problem is not None:
            return _json(400, _problem(400, "VALIDATION", "Invalid policy", problem), problem=True)
        published = self._now()
        self._policy["publishedAtUtc"] = published
        self._policy["publisher"] = call.headers.get("x-agent-client-id") or "admin"
        active = self._active_policy()
        return _json(
            200,
            {
                "policyCode": active["policyCode"],
                "version": active["version"],
                "hash": active["hash"],
                "signed": False,
                "publishedAtUtc": published,
            },
        )

    def _within_effective_window(self) -> bool:
        start = _parse_datetime(self._policy.get("effectiveFrom"))
        end = _parse_datetime(self._policy.get("effectiveTo"))
        now = self._clock()
        return (start is None or start.timestamp() <= now) and (end is None or end.timestamp() >= now)

    def _evaluate(self, action: Mapping[str, Any], context: _Context, agent_id: str) -> dict[str, Any]:
        """``Policies/ConfigurablePolicyEngine.cs``: first matching rule by priority, else the default."""
        policy = self._policy
        version = policy.get("version") or "unversioned"
        fields: dict[str, Any] = {name.lower(): value for name, value in context.parameters.items()}
        for name, value in (
            ("actionId", action.get("actionId")),
            ("agentId", agent_id),
            ("rootAgentId", context.dto.get("rootAgentId")),
            ("initiatingUserId", context.dto.get("initiatingUserId")),
            ("action.risk", action.get("risk")),
            ("action.domain", action.get("domain")),
            ("action.targetSystem", action.get("targetSystem")),
        ):
            if value is not None:
                fields[name.lower()] = value

        within_window = self._within_effective_window()
        applicable = [
            rule
            for rule in ((policy.get("rules") or []) if within_window else [])
            if not rule.get("actionId") or str(rule["actionId"]).lower() == str(action.get("actionId")).lower()
        ]
        for rule in sorted(applicable, key=lambda r: r.get("priority", 0)):
            matched = True
            for condition in rule.get("conditions") or []:
                name = str(condition.get("field", "")).lower()
                present = name in fields and fields[name] is not None
                if not _condition_matches(
                    fields.get(name), present, str(condition.get("operator", "")), condition.get("value")
                ):
                    matched = False
                    break
            if matched:
                decision = str(rule.get("decision"))
                required = rule.get("requiredApprovals")
                return {
                    "decision": decision,
                    "policyCode": policy.get("policyCode", ""),
                    "policyVersion": version,
                    "reasonCode": _reason_code(decision),
                    "reason": rule.get("reason") or f"Matched rule '{rule.get('name')}' ({rule.get('id')}).",
                    "approverRoles": rule.get("approverRoles") or [],
                    "requiredApprovals": required if isinstance(required, int) and required > 1 else 1,
                }
        default = policy.get("defaultDecision") or "DENY"
        return {
            "decision": default,
            "policyCode": policy.get("policyCode", ""),
            "policyVersion": version,
            "reasonCode": _reason_code(default),
            "reason": "No rule matched; default decision applied."
            if within_window
            else "Policy snapshot is outside its effective window; default decision applied.",
            "approverRoles": [],
            "requiredApprovals": 1,
        }

    @staticmethod
    def _apply_posture(computed: str, agent: _Agent, action: Mapping[str, Any]) -> tuple[str, str, str | None]:
        """``Policies/EnforcementGate.cs``: warm-up never opens a HIGH/CRITICAL action."""
        posture = (agent.posture or "ENFORCE").strip().upper()
        tier = catalog.consequence_tier(action)
        if computed == "ALLOW" or posture not in ("OBSERVE", "WARN") or tier in _HIGH_TIERS:
            return computed, "ENFORCED", None
        mode = "WARNED" if posture == "WARN" else "OBSERVED"
        note = (
            f"Would have been {computed} ({_reason_code(computed)}); {mode} because the agent is in "
            f"{posture} warm-up for a {tier}-consequence action."
        )
        return "ALLOW", mode, note

    def _allow(
        self, request: _Request, computed: Mapping[str, Any], effective: Mapping[str, Any], reason: str | None
    ) -> dict[str, Any]:
        try:
            execution = self._execute(request)
        except TargetFailure as failure:
            request.status = "FAILED"
            request.updated = self._now()
            return self._response(
                request,
                request.correlation_id,
                "ALLOW",
                "FAILED",
                computed["policyCode"],
                computed["policyVersion"],
                failure.code,
                failure.message,
                effective=effective,
            )
        receipt = self._mint_receipt(
            request,
            "ALLOW",
            computed["policyVersion"],
            "Succeeded",
            "EXECUTION",
            None,
            execution.target_resource_id,
            [],
        )
        request.status = "SUCCEEDED"
        request.updated = self._now()
        response = self._response(
            request,
            request.correlation_id,
            "ALLOW",
            "SUCCEEDED",
            computed["policyCode"],
            computed["policyVersion"],
            computed["reasonCode"],
            reason,
            effective=effective,
        )
        response["receipt"] = self._receipt_dto(receipt, request.payload_hash)
        response["result"] = None if execution.result is None else json.dumps(execution.result, separators=(",", ":"))
        response["receiptNumber"] = receipt["receiptNumber"]
        response["targetResourceId"] = execution.target_resource_id
        return response

    def _execute(self, request: _Request) -> Execution:
        request.status = "EXECUTING"
        parameters = _plain(request.payload)
        executor = self._executors.get(request.action_id.lower())
        if executor is None and request.action_id.lower() == "refund.issue":
            executor = self._refund_simulator
        if executor is None:
            self.executions.append((request.action_id, parameters))
            return self._sandbox(request)
        outcome = executor(request.action_id, parameters)
        self.executions.append((request.action_id, parameters))
        if isinstance(outcome, Execution):
            return outcome
        if outcome is None:
            return Execution(None, {"ok": True})
        return Execution(None, dict(outcome))

    def _sandbox(self, request: _Request) -> Execution:
        """The gateway's sandbox adapter: a target with nothing behind it yet.

        The action is recorded and receipted, gets a sandbox resource id, and the result
        says in so many words that no real system was called.
        """
        action = self._actions.get(request.action_id.lower(), {})
        resource_id = "SBX-" + request.id.replace("-", "")[:12].upper()
        return Execution(
            resource_id,
            {
                "sandbox": True,
                "actionId": request.action_id,
                "targetSystem": action.get("targetSystem") or "",
                "resourceId": resource_id,
                "note": "Recorded by the AgentPermit test double. No real downstream system was called.",
            },
        )

    def _refund_simulator(self, action_id: str, parameters: dict[str, Any]) -> Execution:
        """``Simulator/RefundLedger.cs``: the gateway's built-in stand-in target."""
        self._refund_sequence += 1
        refund_id = f"RF-{self._refund_sequence:06d}"
        return Execution(
            refund_id,
            {
                "refundId": refund_id,
                "status": "Settled",
                "amount": parameters.get("amount"),
                "currency": parameters.get("currency"),
                "settledAtUtc": self._now(),
                "duplicate": False,
            },
        )

    def _deny(
        self, context: _Context, reason_code: str, reason: str, resolved_agent: str | None = None
    ) -> dict[str, Any]:
        """``ActionRequestService.DenyAsync``: an audited early-exit denial."""
        resolved = resolved_agent is not None
        if resolved:
            self._record_denial(resolved_agent or "", reason_code)
        body_agent = context.dto.get("agentId")
        now = self._now()
        request = _Request(
            id=str(uuid.uuid4()),
            correlation_id=context.correlation_id,
            # An unresolved caller must not be able to reserve a key a real agent will use later.
            idempotency_key=context.key if resolved else f"unresolved:{uuid.uuid4().hex}",
            agent_id=resolved_agent
            if resolved_agent is not None
            else (body_agent if isinstance(body_agent, str) and body_agent.strip() else "(unresolved)"),
            action_id=context.action_id,
            payload=context.parameters,
            payload_hash=context.payload_hash,
            status="DENIED",
            created=now,
            updated=now,
            root_agent_id=_opt_str(context.dto.get("rootAgentId")),
            initiating_user_id=_opt_str(context.dto.get("initiatingUserId")),
            decision={
                "decision": "DENY",
                "policyCode": "Gateway.Validation",
                "policyVersion": "1.0.0",
                "reason": reason,
            },
        )
        self._requests[request.id] = request
        if resolved:
            self._by_key[(request.agent_id.lower(), context.key)] = request.id
        response = self._response(
            request, context.correlation_id, "DENY", "DENIED", "Gateway.Validation", "1.0.0", reason_code, reason
        )
        if resolved:
            self._attach_decision_receipt(response, request, "DENY", "1.0.0", reason_code)
        return response

    def _replay(self, request: _Request) -> dict[str, Any]:
        """``ActionRequestService.BuildReplayResponseAsync``: the current state, flagged replayed."""
        record = request.decision
        response = self._response(
            request,
            request.correlation_id,
            record.get("decision", "DENY"),
            request.status,
            record.get("policyCode", ""),
            record.get("policyVersion", ""),
            None,
            record.get("reason"),
        )
        response["replayed"] = True
        receipt = self._best_receipt(request.id)
        if receipt is not None:
            response["receipt"] = self._receipt_dto(receipt, request.payload_hash)
            response["receiptNumber"] = receipt["receiptNumber"]
        return response

    def _response(
        self,
        request: _Request,
        correlation_id: str,
        decision: str,
        status: str,
        policy_code: str,
        policy_version: str,
        reason_code: str | None,
        reason: str | None,
        effective: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "correlationId": correlation_id,
            "actionRequestId": request.id,
            "actionId": request.action_id,
            "agentId": request.agent_id,
            "decision": decision,
            "status": status,
            "enforcementMode": effective["mode"] if effective else None,
            "computedDecision": effective["computed"] if effective else None,
            "policyCode": policy_code,
            "policyVersion": policy_version,
            "reasonCode": reason_code,
            "reason": reason,
            "payloadHash": request.payload_hash,
            "approvalRequestId": None,
            "receipt": None,
            "result": None,
            "receiptNumber": None,
            "targetResourceId": None,
            "replayed": False,
            "evaluatedAtUtc": self._now(),
        }

    def _status_body(self, request: _Request) -> dict[str, Any]:
        receipt = self._best_receipt(request.id)
        return {
            "actionRequestId": request.id,
            "actionId": request.action_id,
            "agentId": request.agent_id,
            "correlationId": request.correlation_id,
            "decision": request.decision.get("decision"),
            "status": request.status,
            "policyCode": request.decision.get("policyCode"),
            "policyVersion": request.decision.get("policyVersion"),
            "reason": request.decision.get("reason"),
            "payloadHash": request.payload_hash,
            "receipt": self._receipt_dto(receipt, request.payload_hash) if receipt else None,
            "createdAtUtc": request.created,
            "updatedAtUtc": request.updated,
        }

    # ------------------------------------------------------------------ receipts

    def _attach_decision_receipt(
        self, response: dict[str, Any], request: _Request, decision: str, policy_version: str, reason_code: str | None
    ) -> None:
        receipt = self._mint_receipt(
            request, decision, policy_version, "NotExecuted", "DECISION", reason_code, None, []
        )
        response["receipt"] = self._receipt_dto(receipt, request.payload_hash)
        response["receiptNumber"] = receipt["receiptNumber"]

    def _mint_receipt(
        self,
        request: _Request,
        decision: str,
        policy_version: str,
        execution_status: str,
        kind: str,
        reason_code: str | None,
        target_resource_id: str | None,
        approval_ids: list[str],
    ) -> dict[str, Any]:
        """``Services/ReceiptService.cs``: content hash chained to the previous receipt."""
        previous = self._receipts[-1]["receiptHash"] if self._receipts else None
        sequence = len(self._receipts)
        receipt_id = str(uuid.uuid4())
        created = self._now()
        content = {
            "receiptId": receipt_id,
            "kind": kind,
            "sequenceNumber": sequence,
            "actionRequestId": request.id,
            "agentId": request.agent_id,
            "rootAgentId": request.root_agent_id,
            "initiatingUserId": request.initiating_user_id,
            "actionId": request.action_id,
            "decision": decision,
            "reasonCode": reason_code,
            "policyVersion": policy_version,
            "payloadHash": request.payload_hash,
            "approvalIds": approval_ids,
            "executionStatus": execution_status,
            "targetResourceId": target_resource_id,
            "previousReceiptHash": previous,
            "createdAtUtc": created,
        }
        receipt = {
            **content,
            "receiptHash": canonical.hash_text(canonical.canonicalize(content)),
            "receiptNumber": ("RCPT-" + receipt_id.replace("-", ""))[:21].upper(),
            "signature": None,
            "signatureAlgorithm": None,
            "signingKeyId": None,
        }
        self._receipts.append(receipt)
        return receipt

    def _best_receipt(self, request_id: str) -> dict[str, Any] | None:
        mine = [r for r in self._receipts if r["actionRequestId"] == request_id]
        if not mine:
            return None
        executions = [r for r in mine if r["kind"] == "EXECUTION"]
        return (executions or mine)[-1]

    @staticmethod
    def _receipt_dto(receipt: Mapping[str, Any], payload_hash: str) -> dict[str, Any]:
        return {
            "receiptId": receipt["receiptId"],
            "receiptNumber": receipt["receiptNumber"],
            "kind": receipt["kind"],
            "sequenceNumber": receipt["sequenceNumber"],
            "executionStatus": receipt["executionStatus"],
            "targetResourceId": receipt["targetResourceId"],
            "payloadHash": payload_hash,
            "receiptHash": receipt["receiptHash"],
            "previousReceiptHash": receipt["previousReceiptHash"],
            "signature": None,
            "signatureAlgorithm": None,
            "signingKeyId": None,
            "createdAtUtc": receipt["createdAtUtc"],
        }

    # ------------------------------------------------------------------ approvals

    def _approval_id_for(self, target: Any) -> str:
        approval_id = getattr(target, "approval_request_id", None)
        request_id = getattr(target, "action_request_id", None)
        if approval_id is None and request_id is None:
            text = str(target).lower()
            if text in self._approvals:
                return text
            request_id = text
        if approval_id is not None:
            return str(approval_id).lower()
        for approval in self._approvals.values():
            if approval.request_id == str(request_id).lower():
                return approval.id
        raise LookupError(f"no approval exists for {target!r}")

    def _approval_summary(self, approval: _Approval) -> dict[str, Any]:
        request = self._requests[approval.request_id]
        parameters = _plain(request.payload)
        return {
            "approvalRequestId": approval.id,
            "actionRequestId": approval.request_id,
            "actionId": request.action_id,
            "agentId": request.agent_id,
            "amount": parameters.get("amount") if isinstance(parameters.get("amount"), (int, float)) else None,
            "currency": parameters.get("currency") if isinstance(parameters.get("currency"), str) else None,
            "customerId": parameters.get("customerId") if isinstance(parameters.get("customerId"), str) else None,
            "reason": parameters.get("reason") if isinstance(parameters.get("reason"), str) else None,
            "parameters": parameters,
            "initiatingUserId": request.initiating_user_id,
            "status": approval.status,
            "approverRole": approval.approver_role,
            "payloadHash": approval.payload_hash,
            "requestedAtUtc": approval.requested,
            "expiresAtUtc": _format_time(approval.expires_at),
            "requiredApprovals": approval.required_approvals,
            "approvedBy": [who for _, who, verdict in approval.decisions if verdict == "Approved"]
            if approval.required_approvals > 1
            else [],
        }

    def _decide(self, approval_id: str, verb: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """``Services/ApprovalService.cs`` approve / reject, with the controller's status mapping."""
        approval = self._approvals.get(approval_id)
        if approval is None:
            return 404, {
                "approvalRequestId": approval_id,
                "actionRequestId": "00000000-0000-0000-0000-000000000000",
                "outcome": "NotFound",
                "status": "NotFound",
                "message": "Approval request not found.",
                "receipt": None,
            }

        def result(outcome: str, status: str, message: str) -> dict[str, Any]:
            return {
                "approvalRequestId": approval.id,
                "actionRequestId": approval.request_id,
                "outcome": outcome,
                "status": status,
                "message": message,
                "receipt": None,
            }

        if approval.status != "Pending":
            return 409, result(
                "AlreadyDecided", approval.status, f"This approval was already {approval.status.lower()}."
            )
        request = self._requests[approval.request_id]
        if approval.expires_at < self._clock():
            approval.status = "Expired"
            request.status = "EXPIRED"
            request.updated = self._now()
            return 409, result("Expired", "EXPIRED", "This approval has expired and can no longer be actioned.")

        approver = str(body.get("approverId") or "developer").strip()
        approver_key = _email_of(approver)

        if verb == "reject":
            approval.status = "Rejected"
            approval.approver_id = approver
            request.status = "REJECTED"
            request.updated = self._now()
            return 200, result("Rejected", "REJECTED", "Rejected; not executed.")

        initiator = _email_of(request.initiating_user_id)
        if approver_key is not None and initiator is not None and approver_key == initiator:
            return 403, result(
                "SeparationOfDuties",
                approval.status,
                "You asked for this action, so you can't be the one to approve it. A different approver must sign off.",
            )
        owner = (
            _email_of(self._agents[request.agent_id.lower()].owner)
            if request.agent_id.lower() in self._agents
            else None
        )
        if approver_key is not None and owner is not None and approver_key == owner:
            return 403, result(
                "SeparationOfDuties",
                approval.status,
                f"You own the agent '{request.agent_id}', so you can't approve its actions. "
                "A different approver must sign off.",
            )

        expected = body.get("expectedPayloadHash")
        if isinstance(expected, str) and expected.upper() != approval.payload_hash.upper():
            return 409, result(
                "PayloadChanged",
                "Pending",
                "The request payload has changed since approval was requested; execution refused.",
            )

        approved_by = approver
        if approval.required_approvals > 1:
            if approver_key is None:
                return 403, result(
                    "ApproverRoleRequired",
                    approval.status,
                    "This request needs approval from several different people, so each approval must come "
                    "from an identified person.",
                )
            already = any(k == approver_key and v == "Approved" for k, _, v in approval.decisions)
            if not already:
                approval.decisions.append((approver_key, approver, "Approved"))
            approvers = [who for _, who, verdict in approval.decisions if verdict == "Approved"]
            remaining = approval.required_approvals - len(approvers)
            if remaining > 0:
                more = "1 more approver" if remaining == 1 else f"{remaining} more approvers"
                tally = {"approvalsReceived": len(approvers), "approvalsRequired": approval.required_approvals}
                if already:
                    return 409, {
                        **result(
                            "AlreadyApprovedByYou",
                            approval.status,
                            f"You have already approved this request. It needs {more}, other than you, before it runs.",
                        ),
                        **tally,
                    }
                return 202, {
                    **result(
                        "ApprovalRecorded",
                        approval.status,
                        f"Your approval is recorded ({len(approvers)} of {approval.required_approvals}). "
                        f"It needs {more} before it runs.",
                    ),
                    **tally,
                }
            approved_by = "; ".join(approvers)

        approval.status = "Approved"
        approval.approver_id = approved_by
        request.status = "APPROVED"
        try:
            execution = self._execute(request)
        except TargetFailure as failure:
            request.status = "FAILED"
            request.updated = self._now()
            return 502, {
                "type": "https://tools.ietf.org/html/rfc9110#section-15.6.3",
                "title": "Execution failed",
                "status": 502,
                "detail": failure.message,
            }
        receipt = self._mint_receipt(
            request,
            request.decision.get("decision", "REQUIRE_APPROVAL"),
            request.decision.get("policyVersion", "unknown"),
            "Succeeded",
            "EXECUTION",
            None,
            execution.target_resource_id,
            [approval.id],
        )
        request.status = "SUCCEEDED"
        request.updated = self._now()
        response = result("Executed", "SUCCEEDED", "Approved and executed.")
        response["receipt"] = self._receipt_dto(receipt, request.payload_hash)
        return 200, response

    # ------------------------------------------------------------------ MCP

    def _mcp(self, call: RecordedCall, body: bytes) -> tuple[int, dict[str, str], bytes]:
        try:
            message = _loads_raw(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            message = None
        if isinstance(message, list):
            answers = [a for a in (self._mcp_one(m, call) for m in message) if a is not None]
            return _json(200, answers) if answers else (202, {}, b"")
        answer = self._mcp_one(message, call)
        return _json(200, answer) if answer is not None else (202, {}, b"")

    def _mcp_one(self, message: Any, call: RecordedCall) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "Internal error"}}
        raw_id = message.get("id")
        request_id = _plain(raw_id)
        method = message.get("method")
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        def ok(value: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": request_id, "result": value}

        def error(code: int, text: str) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}

        if method == "initialize":
            version = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2024-11-05"
            return ok(
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "AgentPermit", "version": "1.0.0"},
                }
            )
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "ping":
            return ok({})
        if method == "tools/list":
            listed = sorted(self._actions.values(), key=lambda a: str(a["actionId"]).lower())
            return ok({"tools": [self._mcp_tool(a) for a in listed]})
        if method == "tools/call":
            if raw_id is None:
                return None
            name = params.get("name")
            if not isinstance(name, str) or not name.strip():
                return error(-32602, "tool name is required")
            action = self._actions.get(name.lower())
            if action is None:
                return ok(_tool_content(f"Unknown tool '{name}'.", True))
            raw_arguments = params.get("arguments")
            arguments: dict[str, Any] = raw_arguments if isinstance(raw_arguments, dict) else {}
            dto: dict[str, Any] = {"actionId": name, "parameters": {}}
            for key, value in arguments.items():
                if key in ("idempotencyKey", "agentId", "agentIdentity"):
                    dto[key] = value if isinstance(value, str) else None
                else:
                    dto["parameters"][key] = value
            try:
                response = self._process(dto, self._token_agent(call))
            except _Invalid as exc:
                return ok(_tool_content(f"Invalid tool arguments: {exc}", True))
            return ok(_tool_content(json.dumps(response, separators=(",", ":")), False))
        return None if raw_id is None else error(-32601, f"Method not found: {method}")

    @staticmethod
    def _mcp_tool(action: Mapping[str, Any]) -> dict[str, Any]:
        schema = json.loads(json.dumps(action.get("requestSchema") or {"type": "object", "properties": {}}))
        schema.setdefault("type", "object")
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        properties["idempotencyKey"] = {
            "type": "string",
            "minLength": 8,
            "description": "Caller-owned unique id for THIS request (>= 8 chars). A retry with the same key is "
            "de-duplicated; never reuse it for a different action.",
        }
        schema["properties"] = properties
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        if "idempotencyKey" not in required:
            required.append("idempotencyKey")
        schema["required"] = required
        return {
            "name": action["actionId"],
            "description": action.get("displayName") or action["actionId"],
            "inputSchema": schema,
        }

    # ------------------------------------------------------------------ helpers

    def _now(self) -> str:
        return _format_time(self._clock())


class _Invalid(Exception):
    """A malformed envelope: answered with HTTP 400, nothing recorded."""


@dataclass
class _Context:
    dto: dict[str, Any]
    action_id: str
    key: str
    parameters: dict[str, Any]
    payload_hash: str
    correlation_id: str


def _without_nulls(value: Any) -> Any:
    """A field that is null says the same as a field that is absent."""
    if isinstance(value, dict):
        return {name: _without_nulls(item) for name, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value]
    return value


def _policy_problem(authored: Any) -> str | None:
    """``PolicyPublisher.Validate``: what is wrong with an authored snapshot, or ``None``."""
    if not isinstance(authored, dict):
        return "The request body must be a policy snapshot (a JSON object)."
    if not str(authored.get("policyCode") or "").strip():
        return "policyCode is required."
    if not str(authored.get("version") or "").strip():
        return "version is required."
    rules = authored.get("rules")
    if not isinstance(rules, list) or not rules:
        return "at least one rule is required."
    default = authored.get("defaultDecision")
    if default and default not in _DECISIONS:
        return f"invalid defaultDecision '{default}'."
    for rule in rules:
        if not isinstance(rule, dict) or not str(rule.get("id") or "").strip():
            return "every rule needs an id."
        rule_id = rule["id"]
        if rule.get("decision") not in _DECISIONS:
            return f"rule '{rule_id}': invalid decision '{rule.get('decision') or ''}'."
        required = rule.get("requiredApprovals")
        if required is not None:
            if rule["decision"] != "REQUIRE_APPROVAL":
                return f"rule '{rule_id}': requiredApprovals only applies to REQUIRE_APPROVAL rules."
            if isinstance(required, bool) or not isinstance(required, int):
                return f"rule '{rule_id}': requiredApprovals must be a whole number."
            if not 1 <= required <= _MAX_REQUIRED_APPROVALS:
                return f"rule '{rule_id}': requiredApprovals must be between 1 and {_MAX_REQUIRED_APPROVALS}."
        conditions = rule.get("conditions") or []
        if not isinstance(conditions, list):
            return f"rule '{rule_id}': conditions must be a list."
        for condition in conditions:
            operator = condition.get("operator") if isinstance(condition, dict) else None
            if operator not in _OPERATORS:
                return f"rule '{rule_id}': invalid operator '{operator or ''}'."
    return None


def _reason_code(decision: str) -> str:
    return {"ALLOW": "POLICY_ALLOW", "REQUIRE_APPROVAL": "POLICY_REQUIRE_APPROVAL"}.get(decision, "POLICY_DENY")


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _email_of(value: str | None) -> str | None:
    """``ApproverGroupDirectory.ExtractEmail``: ``Name <a@b>`` -> ``a@b``; otherwise the trimmed text.

    Like the gateway, this does not insist on an ``@``: any non-empty identity is a
    distinct person for counting approvals and for separation of duties.
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    opening, closing = text.rfind("<"), text.rfind(">")
    if opening >= 0 and closing > opening:
        text = text[opening + 1 : closing].strip()
    return text.lower() or None


def _format_time(epoch_seconds: float) -> str:
    # The gateway writes seven fractional digits (.NET ticks); keep that shape so the
    # SDK's timestamp parsing is exercised against what it will really receive.
    stamp = datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond:06d}0+00:00"


def _problem(
    status: int, code: str, title: str, detail: str, errors: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    problem: dict[str, Any] = {
        "type": "https://agentpermit.dev/errors/" + code.lower(),
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
        "traceId": "00-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:16] + "-00",
    }
    if errors:
        problem["errors"] = dict(errors)
    return problem


def _tool_content(text: str, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _dump(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _json(
    status: int, value: Any, *, problem: bool = False, extra: Mapping[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Content-Type": "application/problem+json" if problem else "application/json; charset=utf-8"}
    if extra:
        headers.update(extra)
    return status, headers, _dump(value)


def _try_json(body: bytes) -> Any:
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
