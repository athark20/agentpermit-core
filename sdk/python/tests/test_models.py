"""Reading the gateway's answers: decision + status -> outcome, fail closed."""

from __future__ import annotations

from datetime import timezone

import pytest

from agentpermit import (
    ActionCancelled,
    ActionDenied,
    ActionResult,
    ApprovalExpired,
    ApprovalPending,
    ApprovalRejected,
    Decision,
    ExecutionFailed,
    ExecutionInProgress,
    Outcome,
    ProtocolError,
)
from agentpermit.models import Receipt, _parse_datetime, classify_outcome


@pytest.mark.parametrize(
    ("decision", "status", "expected"),
    [
        ("ALLOW", "SUCCEEDED", Outcome.EXECUTED),
        ("ALLOW", "FAILED", Outcome.FAILED),
        ("ALLOW", "EXECUTION_PENDING", Outcome.IN_PROGRESS),
        ("ALLOW", "EXECUTING", Outcome.IN_PROGRESS),
        ("ALLOW", "CANCELLED", Outcome.CANCELLED),
        ("REQUIRE_APPROVAL", "AWAITING_APPROVAL", Outcome.PENDING_APPROVAL),
        ("REQUIRE_APPROVAL", "APPROVED", Outcome.IN_PROGRESS),
        ("REQUIRE_APPROVAL", "EXECUTING", Outcome.IN_PROGRESS),
        ("REQUIRE_APPROVAL", "SUCCEEDED", Outcome.EXECUTED),
        ("REQUIRE_APPROVAL", "REJECTED", Outcome.REJECTED),
        ("REQUIRE_APPROVAL", "EXPIRED", Outcome.EXPIRED),
        ("REQUIRE_APPROVAL", "CANCELLED", Outcome.CANCELLED),
        ("REQUIRE_APPROVAL", "FAILED", Outcome.FAILED),
        ("DENY", "DENIED", Outcome.DENIED),
        # An idempotency-key misuse is a DENY that carries the EARLIER request's status.
        ("DENY", "SUCCEEDED", Outcome.DENIED),
        ("DENY", "AWAITING_APPROVAL", Outcome.DENIED),
        ("allow", "succeeded", Outcome.EXECUTED),
    ],
)
def test_known_pairs(decision: str, status: str, expected: Outcome) -> None:
    assert classify_outcome(decision, status) is expected


@pytest.mark.parametrize(
    ("decision", "status"),
    [
        ("PERMIT", "SUCCEEDED"),  # a decision this SDK does not know
        (None, "SUCCEEDED"),
        ("ALLOW", "SOMETHING_NEW"),
        ("ALLOW", ""),
        ("ALLOW", None),
        ("ALLOW", "AWAITING_APPROVAL"),  # not a pair the gateway can produce
        ("ALLOW", "REJECTED"),
        ("ALLOW", "EXPIRED"),
    ],
)
def test_anything_unrecognised_is_unknown_never_executed(decision: object, status: object) -> None:
    assert classify_outcome(decision, status) is Outcome.UNKNOWN


def response(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "correlationId": "7c1f0c36-2f0d-4a57-9d0e-3d3f6d1a6b11",
        "actionRequestId": "0b7d6c9e-1c64-4a50-8c2e-5a1c3d2e4f60",
        "actionId": "Refund.Issue",
        "agentId": "refund-agent",
        "decision": "ALLOW",
        "status": "SUCCEEDED",
        "enforcementMode": "ENFORCED",
        "computedDecision": None,
        "policyCode": "Refund.Issue.AmountThreshold",
        "policyVersion": "2.0.0",
        "reasonCode": "POLICY_ALLOW",
        "reason": "Amount is below the 250 auto-approve threshold.",
        "payloadHash": "AB" * 32,
        "approvalRequestId": None,
        "receipt": {
            "receiptId": "5f0c1f0e-6f4a-4d3c-9b6a-0a1b2c3d4e5f",
            "receiptNumber": "RCPT-5F0C1F0E6F4A4D3C",
            "kind": "EXECUTION",
            "sequenceNumber": 0,
            "executionStatus": "Succeeded",
            "targetResourceId": "RF-000001",
            "payloadHash": "AB" * 32,
            "receiptHash": "CD" * 32,
            "previousReceiptHash": None,
            "signature": None,
            "signatureAlgorithm": None,
            "signingKeyId": None,
            "createdAtUtc": "2026-11-04T10:15:30.1234567+00:00",
        },
        "result": '{"refundId":"RF-000001","status":"Settled"}',
        "receiptNumber": "RCPT-5F0C1F0E6F4A4D3C",
        "targetResourceId": "RF-000001",
        "replayed": False,
        "evaluatedAtUtc": "2026-11-04T10:15:30.7654321Z",
    }
    body.update(overrides)
    return body


def test_from_response_reads_every_field() -> None:
    result = ActionResult.from_response(response(), expected_payload_hash="ab" * 32)
    assert result.decision is Decision.ALLOW and result.outcome is Outcome.EXECUTED and result.executed
    assert result.terminal and not result.denied and not result.pending_approval
    assert result.action_request_id == "0b7d6c9e-1c64-4a50-8c2e-5a1c3d2e4f60"
    assert result.result == {"refundId": "RF-000001", "status": "Settled"}
    assert result.target_resource_id == "RF-000001"
    assert result.receipt is not None and result.receipt.is_execution and not result.receipt.signed
    assert result.receipt.sequence_number == 0 and result.receipt_number == "RCPT-5F0C1F0E6F4A4D3C"
    assert result.payload_hash_verified is True  # hex case does not matter
    assert result.evaluated_at is not None and result.evaluated_at.tzinfo is not None
    assert result.to_dict()["outcome"] == "executed"
    assert result.raise_for_outcome() is result


def test_payload_hash_verification_states() -> None:
    assert ActionResult.from_response(response()).payload_hash_verified is None
    assert ActionResult.from_response(response(), expected_payload_hash="00" * 32).payload_hash_verified is False


def test_result_that_is_not_json_is_kept_as_text() -> None:
    assert ActionResult.from_response(response(result="plain text")).result == "plain text"
    assert ActionResult.from_response(response(result=None)).result is None


@pytest.mark.parametrize(
    "body", [None, [], "ALLOW", {"status": "SUCCEEDED"}, {"decision": "ALLOW"}, {"decision": 1, "status": "X"}]
)
def test_a_response_without_decision_and_status_is_refused(body: object) -> None:
    with pytest.raises(ProtocolError):
        ActionResult.from_response(body)


@pytest.mark.parametrize(
    ("decision", "status", "error"),
    [
        ("DENY", "DENIED", ActionDenied),
        ("DENY", "SUCCEEDED", ActionDenied),
        ("REQUIRE_APPROVAL", "AWAITING_APPROVAL", ApprovalPending),
        ("REQUIRE_APPROVAL", "APPROVED", ExecutionInProgress),
        ("REQUIRE_APPROVAL", "REJECTED", ApprovalRejected),
        ("REQUIRE_APPROVAL", "EXPIRED", ApprovalExpired),
        ("REQUIRE_APPROVAL", "CANCELLED", ActionCancelled),
        ("ALLOW", "FAILED", ExecutionFailed),
    ],
)
def test_raise_for_outcome(decision: str, status: str, error: type[Exception]) -> None:
    result = ActionResult.from_response(response(decision=decision, status=status, reasonCode="CODE", reason="why"))
    with pytest.raises(error) as caught:
        result.raise_for_outcome()
    assert caught.value.result is result  # type: ignore[attr-defined]
    assert caught.value.reason_code == "CODE" and caught.value.reason == "why"  # type: ignore[attr-defined]
    assert "Refund.Issue" in str(caught.value)


def test_unknown_outcome_raises_protocol_error() -> None:
    result = ActionResult.from_response(response(decision="PERMIT"))
    assert result.decision is Decision.UNKNOWN and result.outcome is Outcome.UNKNOWN and not result.executed
    with pytest.raises(ProtocolError):
        result.raise_for_outcome()


def status(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "actionRequestId": "0b7d6c9e-1c64-4a50-8c2e-5a1c3d2e4f60",
        "actionId": "Refund.Issue",
        "agentId": "refund-agent",
        "correlationId": "7c1f0c36-2f0d-4a57-9d0e-3d3f6d1a6b11",
        "decision": "REQUIRE_APPROVAL",
        "status": "SUCCEEDED",
        "policyCode": "Refund.Issue.AmountThreshold",
        "policyVersion": "2.0.0",
        "reason": "Amount is within the approval band (250-2000); approval required.",
        "payloadHash": "AB" * 32,
        "receipt": response()["receipt"],
        "createdAtUtc": "2026-11-04T10:15:30.1234567+00:00",
        "updatedAtUtc": "2026-11-04T10:16:30.1234567+00:00",
    }
    body.update(overrides)
    return body


def test_from_status_alone() -> None:
    result = ActionResult.from_status(status())
    assert result.outcome is Outcome.EXECUTED and result.reason_code is None
    assert result.target_resource_id == "RF-000001" and result.payload_hash_verified is None


def test_from_status_keeps_what_only_the_first_response_knew() -> None:
    first = ActionResult.from_response(
        response(
            decision="REQUIRE_APPROVAL",
            status="AWAITING_APPROVAL",
            reasonCode="POLICY_REQUIRE_APPROVAL",
            approvalRequestId="11111111-2222-3333-4444-555555555555",
            receipt=None,
            result=None,
        ),
        expected_payload_hash="AB" * 32,
    )
    later = ActionResult.from_status(status(), previous=first)
    assert later.outcome is Outcome.EXECUTED
    assert later.reason_code == "POLICY_REQUIRE_APPROVAL"
    assert later.approval_request_id == "11111111-2222-3333-4444-555555555555"
    assert later.payload_hash_verified is True
    assert later.receipt is not None and later.receipt.is_execution


def test_from_status_refuses_another_requests_status() -> None:
    first = ActionResult.from_response(response())
    with pytest.raises(ProtocolError):
        ActionResult.from_status(status(actionRequestId="99999999-9999-9999-9999-999999999999"), previous=first)


def test_from_status_without_a_decision_is_unknown() -> None:
    assert ActionResult.from_status(status(decision=None)).outcome is Outcome.UNKNOWN
    with pytest.raises(ProtocolError):
        ActionResult.from_status(status(status=None))


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-04T10:15:30.1234567+00:00",
        "2026-11-04T10:15:30.1234567Z",
        "2026-11-04T10:15:30Z",
        "2026-11-04T10:15:30.1+00:00",
        "2026-11-04T10:15:30.12+05:30",
        "2026-11-04T10:15:30.123+00:00",
        "2026-11-04T10:15:30.1234+00:00",
        "2026-11-04T10:15:30.12345-08:00",
        "2026-11-04T10:15:30.123456+00:00",
        "2026-11-04T10:15:30",
    ],
)
def test_dotnet_timestamps_parse_on_every_supported_python(text: str) -> None:
    parsed = _parse_datetime(text)
    assert parsed is not None and parsed.tzinfo is not None
    assert parsed.astimezone(timezone.utc).year == 2026 and parsed.second == 30


def test_timestamp_fraction_is_kept_to_the_microsecond() -> None:
    assert _parse_datetime("2026-11-04T10:15:30.1234567+00:00").microsecond == 123456  # type: ignore[union-attr]
    assert _parse_datetime("2026-11-04T10:15:30.12+00:00").microsecond == 120000  # type: ignore[union-attr]
    assert _parse_datetime("2026-11-04T10:15:30+00:00").microsecond == 0  # type: ignore[union-attr]


@pytest.mark.parametrize("text", [None, "", "   ", "not a date", 12345])
def test_unparsable_timestamps_do_not_fail_the_response(text: object) -> None:
    assert _parse_datetime(text) is None


def test_receipt_from_payload_tolerates_missing_fields() -> None:
    assert Receipt.from_payload(None) is None
    receipt = Receipt.from_payload({"kind": "DECISION", "sequenceNumber": True})
    assert receipt is not None and not receipt.is_execution and receipt.sequence_number is None


def test_describe_is_readable_for_every_outcome() -> None:
    for decision, state in [
        ("ALLOW", "SUCCEEDED"),
        ("DENY", "DENIED"),
        ("REQUIRE_APPROVAL", "AWAITING_APPROVAL"),
        ("ALLOW", "EXECUTING"),
        ("REQUIRE_APPROVAL", "REJECTED"),
        ("REQUIRE_APPROVAL", "EXPIRED"),
        ("ALLOW", "CANCELLED"),
        ("ALLOW", "FAILED"),
        ("WHAT", "EVER"),
    ]:
        text = ActionResult.from_response(response(decision=decision, status=state)).describe()
        assert text.startswith("Refund.Issue") and len(text) > 20
