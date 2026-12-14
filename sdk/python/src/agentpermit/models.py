"""Typed views of the gateway's responses.

The gateway reports two things that have to be read together:

* ``decision`` - what policy said: ``ALLOW``, ``DENY`` or ``REQUIRE_APPROVAL``.
* ``status`` - where the request is in its lifecycle: ``SUCCEEDED``,
  ``AWAITING_APPROVAL``, ``REJECTED`` and so on.

Neither is enough alone. An approved request still reports ``REQUIRE_APPROVAL`` as its
decision once it has run, and an idempotency-key misuse is a ``DENY`` that carries the
status of the *earlier* request. :class:`Outcome` folds the pair into the one question
a caller has - *did the action run, and if not, why* - and anything unrecognised maps
to :attr:`Outcome.UNKNOWN`, never to "executed".
"""

from __future__ import annotations

import enum
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .errors import (
    ActionCancelled,
    ActionDenied,
    ApprovalExpired,
    ApprovalPending,
    ApprovalRejected,
    ExecutionFailed,
    ExecutionInProgress,
    ProtocolError,
)

__all__ = ["Decision", "Outcome", "Receipt", "ActionResult", "classify_outcome"]


class Decision(str, enum.Enum):
    """The policy decision, exactly as the gateway names it."""

    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    #: The gateway sent a decision this SDK version does not know. Never permission.
    UNKNOWN = "UNKNOWN"

    @classmethod
    def parse(cls, value: object) -> Decision:
        if isinstance(value, str):
            try:
                return cls(value.strip().upper())
            except ValueError:
                return cls.UNKNOWN
        return cls.UNKNOWN


class Outcome(str, enum.Enum):
    """What actually happened to the action."""

    #: The action ran against its target. ``receipt`` is the execution receipt.
    EXECUTED = "executed"
    #: Refused by policy, by a safety control or by a validation step. Do not retry.
    DENIED = "denied"
    #: Waiting for a human approver. Nothing has run.
    PENDING_APPROVAL = "pending_approval"
    #: Accepted (allowed or approved) and still executing.
    IN_PROGRESS = "in_progress"
    #: A human approver declined it. Nothing ran.
    REJECTED = "rejected"
    #: The approval window closed. Nothing ran.
    EXPIRED = "expired"
    #: Cancelled before it ran.
    CANCELLED = "cancelled"
    #: Allowed, but the target system refused or failed it.
    FAILED = "failed"
    #: The SDK could not interpret the answer. Treated as "did not run".
    UNKNOWN = "unknown"


_IN_PROGRESS_STATES = frozenset(
    {"RECEIVED", "VALIDATED", "POLICY_EVALUATED", "APPROVED", "EXECUTION_PENDING", "EXECUTING"}
)


def classify_outcome(decision: object, status: object) -> Outcome:
    """Fold the gateway's ``decision`` and ``status`` into one :class:`Outcome`.

    The mapping follows ``Domain/RequestState.cs`` and is closed: only the pairs the
    gateway can legitimately produce are recognised.
    """
    parsed = Decision.parse(decision)
    state = status.strip().upper() if isinstance(status, str) else ""

    # A DENY is a denial whatever the lifecycle state says. An idempotency-key misuse,
    # for instance, is reported as DENY with the earlier request's (possibly SUCCEEDED)
    # status - reading the status first would report a refused call as executed.
    if parsed is Decision.DENY:
        return Outcome.DENIED
    if parsed is Decision.UNKNOWN:
        return Outcome.UNKNOWN

    if state == "SUCCEEDED":
        return Outcome.EXECUTED
    if state == "FAILED":
        return Outcome.FAILED
    if state == "DENIED":
        return Outcome.DENIED
    if state in _IN_PROGRESS_STATES:
        return Outcome.IN_PROGRESS
    if parsed is Decision.REQUIRE_APPROVAL:
        if state == "AWAITING_APPROVAL":
            return Outcome.PENDING_APPROVAL
        if state == "REJECTED":
            return Outcome.REJECTED
        if state == "EXPIRED":
            return Outcome.EXPIRED
    if state == "CANCELLED":
        return Outcome.CANCELLED
    return Outcome.UNKNOWN


_FRACTION = re.compile(r"\.(\d+)")


def _parse_datetime(value: object) -> datetime | None:
    """Parse the gateway's timestamps (``2026-11-04T10:15:30.1234567+00:00``).

    .NET writes up to seven fractional digits and drops trailing zeros, so anything
    from none to seven can arrive. Python before 3.11 accepts only three or six and
    no ``Z`` suffix, so the fraction is normalised to six digits first. Returns
    ``None`` when absent or unparsable rather than failing a whole response over a
    timestamp.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _FRACTION.sub(lambda match: "." + match.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


@dataclass(frozen=True)
class Receipt:
    """A signed, hash-chained receipt for a decision or an execution."""

    receipt_id: str | None
    receipt_number: str | None
    #: ``EXECUTION`` (the action ran) or ``DECISION`` (a DENY / REQUIRE_APPROVAL verdict).
    kind: str
    sequence_number: int | None
    execution_status: str | None
    target_resource_id: str | None
    payload_hash: str | None
    receipt_hash: str | None
    previous_receipt_hash: str | None
    #: Detached RS256 signature over ``receipt_hash``; ``None`` when signing is not configured.
    signature: str | None
    signature_algorithm: str | None
    signing_key_id: str | None
    created_at: datetime | None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_execution(self) -> bool:
        return self.kind.upper() == "EXECUTION"

    @property
    def signed(self) -> bool:
        return bool(self.signature)

    @classmethod
    def from_payload(cls, payload: object) -> Receipt | None:
        if not isinstance(payload, Mapping):
            return None
        sequence = payload.get("sequenceNumber")
        return cls(
            receipt_id=_text(payload.get("receiptId")),
            receipt_number=_text(payload.get("receiptNumber")),
            kind=str(payload.get("kind") or "EXECUTION"),
            sequence_number=sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else None,
            execution_status=_text(payload.get("executionStatus")),
            target_resource_id=_text(payload.get("targetResourceId")),
            payload_hash=_text(payload.get("payloadHash")),
            receipt_hash=_text(payload.get("receiptHash")),
            previous_receipt_hash=_text(payload.get("previousReceiptHash")),
            signature=_text(payload.get("signature")),
            signature_algorithm=_text(payload.get("signatureAlgorithm")),
            signing_key_id=_text(payload.get("signingKeyId")),
            created_at=_parse_datetime(payload.get("createdAtUtc")),
            raw=dict(payload),
        )


@dataclass(frozen=True)
class ActionResult:
    """The gateway's answer for one action request, at one point in time."""

    action_id: str
    agent_id: str
    decision: Decision
    #: The lifecycle state exactly as the gateway reported it (``SUCCEEDED``, ...).
    status: str
    outcome: Outcome
    action_request_id: str | None = None
    correlation_id: str | None = None
    reason_code: str | None = None
    reason: str | None = None
    policy_code: str | None = None
    policy_version: str | None = None
    #: ``ENFORCED``, or ``OBSERVED`` / ``WARNED`` when a warm-up posture let a block through.
    enforcement_mode: str | None = None
    #: What policy computed, present only when a warm-up posture downgraded it to ALLOW.
    computed_decision: str | None = None
    payload_hash: str | None = None
    #: The hash the SDK computed for the parameters it sent (``None`` for status reads).
    expected_payload_hash: str | None = None
    approval_request_id: str | None = None
    receipt: Receipt | None = None
    #: The target's result, parsed from JSON when possible. Only present on the response
    #: that carried the execution; a later status read does not repeat it.
    result: Any = None
    target_resource_id: str | None = None
    #: True when the gateway replayed an earlier request with the same idempotency key.
    replayed: bool = False
    evaluated_at: datetime | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    # -- convenience -----------------------------------------------------------------

    @property
    def executed(self) -> bool:
        return self.outcome is Outcome.EXECUTED

    @property
    def denied(self) -> bool:
        return self.outcome is Outcome.DENIED

    @property
    def pending_approval(self) -> bool:
        return self.outcome is Outcome.PENDING_APPROVAL

    @property
    def terminal(self) -> bool:
        """False while the request can still change (awaiting approval or executing)."""
        return self.outcome not in (Outcome.PENDING_APPROVAL, Outcome.IN_PROGRESS)

    @property
    def receipt_number(self) -> str | None:
        return self.receipt.receipt_number if self.receipt else None

    @property
    def payload_hash_verified(self) -> bool | None:
        """Whether the gateway recorded exactly the payload this SDK sent.

        ``True`` / ``False`` when both hashes are known, ``None`` otherwise (for
        example on a status read, where the SDK does not have the parameters).
        """
        if not self.payload_hash or not self.expected_payload_hash:
            return None
        return self.payload_hash.upper() == self.expected_payload_hash.upper()

    def describe(self) -> str:
        """One line a person can read: what happened and why."""
        why = self.reason or self.reason_code or "no reason given"
        if self.outcome is Outcome.EXECUTED:
            ref = self.target_resource_id or self.receipt_number or self.action_request_id
            return f"{self.action_id} was executed ({ref})."
        if self.outcome is Outcome.DENIED:
            code = f" [{self.reason_code}]" if self.reason_code else ""
            return f"{self.action_id} was denied{code}: {why}"
        if self.outcome is Outcome.PENDING_APPROVAL:
            return f"{self.action_id} is waiting for human approval: {why}"
        if self.outcome is Outcome.IN_PROGRESS:
            return f"{self.action_id} was accepted and is still executing."
        if self.outcome is Outcome.REJECTED:
            return f"{self.action_id} was rejected by an approver and did not run."
        if self.outcome is Outcome.EXPIRED:
            return f"{self.action_id} was not approved in time and did not run."
        if self.outcome is Outcome.CANCELLED:
            return f"{self.action_id} was cancelled and did not run."
        if self.outcome is Outcome.FAILED:
            code = f" [{self.reason_code}]" if self.reason_code else ""
            return f"{self.action_id} was allowed but the target system failed it{code}: {why}"
        return (
            f"{self.action_id}: the gateway's answer could not be interpreted "
            f"(decision={self.raw.get('decision')!r}, status={self.status!r}). Treated as not executed."
        )

    def raise_for_outcome(self) -> ActionResult:
        """Return ``self`` if the action ran; otherwise raise the matching exception.

        The "do it or tell me why not" contract, for callers that prefer exceptions to
        branching::

            result = client.request_action(...).raise_for_outcome()
        """
        message = self.describe()
        if self.outcome is Outcome.EXECUTED:
            return self
        if self.outcome is Outcome.DENIED:
            raise ActionDenied(message, self)
        if self.outcome is Outcome.PENDING_APPROVAL:
            raise ApprovalPending(message, self)
        if self.outcome is Outcome.IN_PROGRESS:
            raise ExecutionInProgress(message, self)
        if self.outcome is Outcome.REJECTED:
            raise ApprovalRejected(message, self)
        if self.outcome is Outcome.EXPIRED:
            raise ApprovalExpired(message, self)
        if self.outcome is Outcome.CANCELLED:
            raise ActionCancelled(message, self)
        if self.outcome is Outcome.FAILED:
            raise ExecutionFailed(message, self)
        raise ProtocolError(message)

    def to_dict(self) -> dict[str, Any]:
        """A JSON-serialisable summary (for logs, tool artifacts and checkpoints)."""
        return {
            "outcome": self.outcome.value,
            "decision": self.decision.value,
            "status": self.status,
            "actionId": self.action_id,
            "agentId": self.agent_id,
            "actionRequestId": self.action_request_id,
            "approvalRequestId": self.approval_request_id,
            "correlationId": self.correlation_id,
            "reasonCode": self.reason_code,
            "reason": self.reason,
            "policyCode": self.policy_code,
            "policyVersion": self.policy_version,
            "enforcementMode": self.enforcement_mode,
            "computedDecision": self.computed_decision,
            "payloadHash": self.payload_hash,
            "payloadHashVerified": self.payload_hash_verified,
            "receiptNumber": self.receipt_number,
            "receiptKind": self.receipt.kind if self.receipt else None,
            "receiptHash": self.receipt.receipt_hash if self.receipt else None,
            "targetResourceId": self.target_resource_id,
            "result": self.result,
            "replayed": self.replayed,
        }

    # -- construction ----------------------------------------------------------------

    @classmethod
    def from_response(cls, payload: object, *, expected_payload_hash: str | None = None) -> ActionResult:
        """Build from the body of ``POST /api/actions/request``."""
        if not isinstance(payload, Mapping):
            raise ProtocolError("the gateway returned a response that is not a JSON object")
        decision_raw = payload.get("decision")
        status_raw = payload.get("status")
        if not isinstance(decision_raw, str) or not isinstance(status_raw, str):
            raise ProtocolError("the gateway's response has no decision or status; refusing to interpret it")
        receipt = Receipt.from_payload(payload.get("receipt"))
        return cls(
            action_id=str(payload.get("actionId") or ""),
            agent_id=str(payload.get("agentId") or ""),
            decision=Decision.parse(decision_raw),
            status=status_raw,
            outcome=classify_outcome(decision_raw, status_raw),
            action_request_id=_text(payload.get("actionRequestId")),
            correlation_id=_text(payload.get("correlationId")),
            reason_code=_text(payload.get("reasonCode")),
            reason=_text(payload.get("reason")),
            policy_code=_text(payload.get("policyCode")),
            policy_version=_text(payload.get("policyVersion")),
            enforcement_mode=_text(payload.get("enforcementMode")),
            computed_decision=_text(payload.get("computedDecision")),
            payload_hash=_text(payload.get("payloadHash")),
            expected_payload_hash=expected_payload_hash,
            approval_request_id=_text(payload.get("approvalRequestId")),
            receipt=receipt,
            result=_parse_result(payload.get("result")),
            target_resource_id=_text(payload.get("targetResourceId"))
            or (receipt.target_resource_id if receipt else None),
            replayed=payload.get("replayed") is True,
            evaluated_at=_parse_datetime(payload.get("evaluatedAtUtc")),
            raw=dict(payload),
        )

    @classmethod
    def from_status(cls, payload: object, *, previous: ActionResult | None = None) -> ActionResult:
        """Build from the body of ``GET /api/actions/{id}``.

        The status body is narrower than the request response (no reason code, no
        approval id, no result). ``previous`` - an earlier result for the *same*
        request - fills those in so a caller polling an approval keeps one coherent
        object.
        """
        if not isinstance(payload, Mapping):
            raise ProtocolError("the gateway returned a status that is not a JSON object")
        status_raw = payload.get("status")
        decision_raw = payload.get("decision")
        if not isinstance(status_raw, str):
            raise ProtocolError("the gateway's status has no lifecycle state; refusing to interpret it")
        request_id = _text(payload.get("actionRequestId"))
        asked_for = previous.action_request_id if previous is not None else None
        if asked_for and request_id and asked_for.lower() != request_id.lower():
            raise ProtocolError("the gateway returned the status of a different action request than the one asked for")
        receipt = Receipt.from_payload(payload.get("receipt"))
        current = cls(
            action_id=str(payload.get("actionId") or ""),
            agent_id=str(payload.get("agentId") or ""),
            decision=Decision.parse(decision_raw),
            status=status_raw,
            outcome=classify_outcome(decision_raw, status_raw),
            action_request_id=request_id,
            correlation_id=_text(payload.get("correlationId")),
            reason=_text(payload.get("reason")),
            policy_code=_text(payload.get("policyCode")),
            policy_version=_text(payload.get("policyVersion")),
            payload_hash=_text(payload.get("payloadHash")),
            receipt=receipt,
            target_resource_id=receipt.target_resource_id if receipt else None,
            raw=dict(payload),
        )
        if previous is None:
            return current
        same_decision = previous.decision is current.decision
        return replace(
            current,
            reason_code=previous.reason_code if same_decision else None,
            reason=current.reason or (previous.reason if same_decision else None),
            enforcement_mode=previous.enforcement_mode,
            computed_decision=previous.computed_decision,
            expected_payload_hash=previous.expected_payload_hash,
            approval_request_id=previous.approval_request_id,
            evaluated_at=previous.evaluated_at,
        )


def _parse_result(value: object) -> Any:
    """``result`` arrives as a JSON string (the adapter's result document) or null."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value
