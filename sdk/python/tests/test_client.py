"""The blocking client against the in-memory gateway."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest

from agentpermit import (
    ActionDenied,
    AgentPermitClient,
    ApprovalExpired,
    ApprovalPending,
    ApprovalRejected,
    AuthenticationError,
    ConfigurationError,
    Decision,
    ExecutionFailed,
    GatewayError,
    IdempotencyKeyConflict,
    NotFoundError,
    Outcome,
    ProtocolError,
    RequestRejected,
    derive_idempotency_key,
    new_idempotency_key,
    payload_hash,
)
from agentpermit.testing import REFUND_ACTION, FakeGateway, TargetFailure

from conftest import AGENT, Sleeps, no_sleep, refund


def canned(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.MockTransport:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.MockTransport(lambda request: httpx.Response(status, content=content, headers=headers))


# ---------------------------------------------------------------- the three decisions


def test_allow_executes_and_returns_a_receipt(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    result = permit.request_action("Refund.Issue", refund(100), idempotency_key="order-1-refund")

    assert result.decision is Decision.ALLOW and result.outcome is Outcome.EXECUTED
    assert result.status == "SUCCEEDED" and result.reason_code == "POLICY_ALLOW"
    assert result.target_resource_id == "RF-000001"
    assert result.result["refundId"] == "RF-000001"
    assert result.receipt is not None and result.receipt.kind == "EXECUTION"
    assert result.receipt.execution_status == "Succeeded"
    assert result.payload_hash == payload_hash(refund(100)) and result.payload_hash_verified is True
    assert gateway.executions == [("Refund.Issue", refund(100))]


def test_require_approval_does_not_execute(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    result = permit.request_action("Refund.Issue", refund(750), idempotency_key="order-2-refund")

    assert result.decision is Decision.REQUIRE_APPROVAL and result.pending_approval and not result.terminal
    assert result.status == "AWAITING_APPROVAL" and result.approval_request_id
    assert result.receipt is not None and result.receipt.kind == "DECISION"
    assert result.receipt.execution_status == "NotExecuted"
    assert gateway.executions == []


def test_deny_is_data_not_an_exception(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    result = permit.request_action("Refund.Issue", refund(9000), idempotency_key="order-3-refund")

    assert result.denied and result.reason_code == "POLICY_DENY" and "2000" in (result.reason or "")
    assert result.receipt is not None and result.receipt.kind == "DECISION"
    assert gateway.executions == []
    with pytest.raises(ActionDenied):
        result.raise_for_outcome()


# ---------------------------------------------------------------- what goes on the wire


def test_request_body_matches_the_gateway_contract(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    permit.request_action(
        "Refund.Issue",
        refund(Decimal("100.50")),
        idempotency_key="  order-4-refund  ",
        initiating_user_id="sara@example.com",
        root_agent_id="orchestrator",
        business_context={"ticket": "T-1"},
        delegation_chain=[{"agentId": "orchestrator"}, {"agentId": AGENT}],
    )
    call = gateway.calls[-1]
    assert (call.method, call.path) == ("POST", "/api/actions/request")
    body = call.body
    assert set(body) == {
        "actionId",
        "agentId",
        "correlationId",
        "idempotencyKey",
        "rootAgentId",
        "initiatingUserId",
        "parameters",
        "businessContext",
        "delegationChain",
    }
    assert body["actionId"] == "Refund.Issue" and body["agentId"] == AGENT
    assert body["idempotencyKey"] == "order-4-refund"  # trimmed, as the gateway does
    assert str(uuid.UUID(body["correlationId"])) == body["correlationId"]
    assert body["parameters"]["amount"] == 100.5
    assert body["delegationChain"] == [{"agentId": "orchestrator", "sequence": 1}, {"agentId": AGENT, "sequence": 2}]
    assert "agentIdentity" not in body  # only a trusted connector may carry a badge
    assert call.headers["content-type"] == "application/json"
    assert call.headers["user-agent"].startswith("agentpermit-python/")
    assert "authorization" not in call.headers


def test_optional_fields_are_omitted_when_not_given(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    permit.request_action("Refund.Issue", refund(), idempotency_key="order-5-refund")
    assert set(gateway.calls[-1].body) == {"actionId", "agentId", "correlationId", "idempotencyKey", "parameters"}


def test_supplied_correlation_id_is_sent_and_returned(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    correlation = str(uuid.uuid4())
    result = permit.request_action(
        "Refund.Issue", refund(), idempotency_key="order-6-refund", correlation_id=correlation
    )
    assert gateway.calls[-1].body["correlationId"] == correlation == result.correlation_id


def test_base_path_is_preserved() -> None:
    gateway = FakeGateway(agents=[AGENT], base_path="/agentpermit")
    assert gateway.base_url.endswith("/agentpermit")
    with gateway.client(AGENT) as permit:
        assert permit.request_action("Refund.Issue", refund(), idempotency_key="order-7-refund").executed
        assert "Refund.Issue" in {a.action_id for a in permit.list_actions()}
    assert {c.path for c in gateway.calls} == {"/agentpermit/api/actions/request", "/agentpermit/mcp"}
    # trailing slashes on the base URL do not double up
    with AgentPermitClient(gateway.base_url + "//", agent_id=AGENT, transport=gateway.transport()) as permit:
        assert permit.request_action("Refund.Issue", refund(), idempotency_key="order-8-refund").executed


def test_extra_headers_are_sent_but_cannot_replace_the_token() -> None:
    gateway = FakeGateway(agents=[AGENT], tokens={"good-token": AGENT})
    with gateway.client(
        AGENT, token="good-token", headers={"Ocp-Apim-Subscription-Key": "sub", "Authorization": "Bearer nope"}
    ) as permit:
        assert permit.request_action("Refund.Issue", refund(), idempotency_key="order-9-refund").executed
    headers = gateway.calls[-1].headers
    assert headers["ocp-apim-subscription-key"] == "sub" and headers["authorization"] == "Bearer good-token"


# ---------------------------------------------------------------- misuse is caught before sending


@pytest.mark.parametrize(
    "kwargs",
    [
        {"idempotency_key": "short"},
        {"idempotency_key": "        "},
        {"idempotency_key": None},
        {"idempotency_key": "k" * 201},
        {"idempotency_key": "order-1-refund", "correlation_id": "not-a-uuid"},
        {"idempotency_key": "order-1-refund", "business_context": ["not", "an", "object"]},
        {"idempotency_key": "order-1-refund", "delegation_chain": [{"sequence": 1}]},
        {"idempotency_key": "order-1-refund", "agent_id": "x" * 201},
    ],
)
def test_bad_arguments_never_reach_the_gateway(gateway: FakeGateway, permit: AgentPermitClient, kwargs: Any) -> None:
    with pytest.raises(ConfigurationError):
        permit.request_action("Refund.Issue", refund(), **kwargs)
    assert gateway.calls == []


@pytest.mark.parametrize(
    "parameters", [None, [1, 2], "amount=1", {"amount": float("nan")}, {"when": object()}, {1: "x"}]
)
def test_bad_parameters_never_reach_the_gateway(
    gateway: FakeGateway, permit: AgentPermitClient, parameters: Any
) -> None:
    with pytest.raises(ConfigurationError):
        permit.request_action("Refund.Issue", parameters, idempotency_key="order-1-refund")
    assert gateway.calls == []


@pytest.mark.parametrize("action_id", ["", "  ", "ab", None, "x" * 201])
def test_bad_action_id_never_reaches_the_gateway(
    gateway: FakeGateway, permit: AgentPermitClient, action_id: Any
) -> None:
    with pytest.raises(ConfigurationError):
        permit.request_action(action_id, refund(), idempotency_key="order-1-refund")
    assert gateway.calls == []


@pytest.mark.parametrize("kwargs", [{"agent_id": ""}, {"agent_id": None}])
def test_agent_id_is_required(kwargs: Any) -> None:
    with pytest.raises(ConfigurationError):
        AgentPermitClient("http://localhost:8080", **kwargs)


@pytest.mark.parametrize("base_url", ["", None, "localhost:8080", "ftp://host"])
def test_base_url_must_be_http(base_url: Any) -> None:
    with pytest.raises(ConfigurationError):
        AgentPermitClient(base_url, agent_id=AGENT)


def test_http_client_and_transport_are_exclusive() -> None:
    with pytest.raises(ConfigurationError):
        AgentPermitClient(
            "http://x",
            agent_id=AGENT,
            http_client=httpx.Client(),
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )


def test_a_supplied_http_client_is_not_closed() -> None:
    gateway = FakeGateway(agents=[AGENT])
    http = httpx.Client(transport=gateway.transport())
    with AgentPermitClient(gateway.base_url, agent_id=AGENT, http_client=http) as permit:
        assert permit.request_action("Refund.Issue", refund(), idempotency_key="order-1-refund").executed
    assert not http.is_closed
    http.close()


# ---------------------------------------------------------------- idempotency


def test_same_key_and_payload_replays_and_runs_once(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    first = permit.request_action("Refund.Issue", refund(100), idempotency_key="order-10-refund")
    second = permit.request_action("Refund.Issue", refund(100), idempotency_key="order-10-refund")

    assert not first.replayed and second.replayed and second.executed
    assert second.action_request_id == first.action_request_id
    assert second.receipt is not None and first.receipt is not None
    assert second.receipt.receipt_id == first.receipt.receipt_id
    assert len(gateway.executions) == 1


def test_key_order_of_parameters_does_not_break_a_replay(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    permit.request_action("Refund.Issue", refund(100), idempotency_key="order-11-refund")
    reordered = dict(reversed(list(refund(100).items())))
    assert permit.request_action("Refund.Issue", reordered, idempotency_key="order-11-refund").replayed


def test_same_key_with_a_different_payload_is_a_denial(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    permit.request_action("Refund.Issue", refund(100), idempotency_key="order-12-refund")
    clash = permit.request_action("Refund.Issue", refund(120), idempotency_key="order-12-refund")

    # The gateway reports DENY with the EARLIER request's status (SUCCEEDED). The outcome must follow
    # the decision, or a refused call would read as executed.
    assert clash.decision is Decision.DENY and clash.status == "SUCCEEDED"
    assert clash.outcome is Outcome.DENIED and not clash.executed
    assert clash.reason_code == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert len(gateway.executions) == 1


def test_the_number_text_is_part_of_the_payload(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    permit.request_action("Refund.Issue", refund(100), idempotency_key="order-13-refund")
    # 100 and 100.0 are different payloads to the gateway, so this is a key reuse, not a replay.
    assert (
        permit.request_action("Refund.Issue", refund(100.0), idempotency_key="order-13-refund").reason_code
        == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    )


def test_reusing_a_key_for_another_action_is_refused_by_the_sdk(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    gateway.register_action(
        {
            "actionId": "Order.Cancel",
            "displayName": "Cancel an order",
            "consequenceTier": "LOW",
            "requestSchema": {"type": "object"},
        }
    )
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    parameters = {"orderId": "8841"}
    gateway.register_action(
        {
            "actionId": "Order.Lookup",
            "displayName": "Look up an order",
            "consequenceTier": "LOW",
            "requestSchema": {"type": "object"},
        }
    )
    assert permit.request_action("Order.Lookup", parameters, idempotency_key="order-8841-step").executed

    # Same key, same parameters, different action: the gateway replays the lookup. That answer says
    # nothing about the cancellation, and must not be returned as if it did.
    with pytest.raises(IdempotencyKeyConflict) as caught:
        permit.request_action("Order.Cancel", parameters, idempotency_key="order-8841-step")
    assert caught.value.recorded_action_id == "Order.Lookup" and caught.value.requested_action_id == "Order.Cancel"
    assert [action for action, _ in gateway.executions] == ["Order.Lookup"]


def test_keys_are_private_to_an_agent(gateway: FakeGateway) -> None:
    gateway.register_agent("other-agent")
    with no_sleep(gateway.client(AGENT)) as a, no_sleep(gateway.client("other-agent")) as b:
        first = a.request_action("Refund.Issue", refund(100), idempotency_key="shared-key-1")
        second = b.request_action("Refund.Issue", refund(100), idempotency_key="shared-key-1")
    assert not second.replayed and second.action_request_id != first.action_request_id
    assert len(gateway.executions) == 2


def test_key_helpers() -> None:
    assert derive_idempotency_key("order", 8841, "refund") == derive_idempotency_key("order", 8841, "refund")
    assert derive_idempotency_key("ab", "c") != derive_idempotency_key("a", "bc")
    assert derive_idempotency_key("x", prefix="shop").startswith("shop-")
    assert new_idempotency_key() != new_idempotency_key() and len(new_idempotency_key()) >= 8
    with pytest.raises(ConfigurationError):
        derive_idempotency_key()
    with pytest.raises(ConfigurationError):
        derive_idempotency_key("order", None)


# ---------------------------------------------------------------- denials before policy


def test_unregistered_agent_is_denied_without_a_receipt(gateway: FakeGateway) -> None:
    with gateway.client("rogue-agent") as rogue:
        result = rogue.request_action("Refund.Issue", refund(), idempotency_key="rogue-key-1")
    assert result.denied and result.reason_code == "AGENT_NOT_REGISTERED" and result.receipt is None


def test_unknown_action_and_invalid_parameters_are_denials(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    unknown = permit.request_action("Unknown.Action", refund(), idempotency_key="unknown-key-1")
    invalid = permit.request_action("Refund.Issue", refund(currency="USD"), idempotency_key="invalid-key-1")
    assert unknown.denied and unknown.reason_code == "UNKNOWN_ACTION"
    assert invalid.denied and invalid.reason_code == "INVALID_PARAMETERS" and "const" in (invalid.reason or "")
    assert gateway.executions == []


def test_frozen_system_and_quarantined_agent(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    gateway.freeze("Incident 42")
    frozen = permit.request_action("Refund.Issue", refund(), idempotency_key="frozen-key-1")
    assert frozen.denied and frozen.reason_code == "SYSTEM_FROZEN" and frozen.reason == "Incident 42"
    gateway.unfreeze()
    gateway.quarantine(AGENT)
    assert (
        permit.request_action("Refund.Issue", refund(), idempotency_key="quarantine-key-1").reason_code
        == "AGENT_QUARANTINED"
    )
    gateway.lift_quarantine(AGENT)
    assert permit.request_action("Refund.Issue", refund(), idempotency_key="after-lift-key-1").executed


def test_warm_up_posture_is_reported_not_hidden(gateway: FakeGateway) -> None:
    gateway.register_agent("new-agent", enforcement_posture="OBSERVE")
    gateway.register_action(
        {
            "actionId": "Note.Add",
            "displayName": "Add a note",
            "consequenceTier": "LOW",
            "requestSchema": {"type": "object"},
        }
    )
    with gateway.client("new-agent") as permit:
        low = permit.request_action("Note.Add", {"text": "hello"}, idempotency_key="warmup-key-1")
        high = permit.request_action("Refund.Issue", refund(9000), idempotency_key="warmup-key-2")
    # LOW consequence + OBSERVE: let through, but the would-have-been decision is on the record.
    assert low.executed and low.enforcement_mode == "OBSERVED" and low.computed_decision == "DENY"
    # HIGH consequence is binding from day one, whatever the posture.
    assert high.denied and high.enforcement_mode == "ENFORCED" and high.computed_decision is None


def test_target_failure_is_allowed_but_not_executed(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    def on_hold(action_id: str, parameters: dict[str, Any]) -> None:
        raise TargetFailure("VENDOR_ON_HOLD", "Vendor V-1 is on payment hold.")

    gateway.register_action(
        {"actionId": "Payment.Issue", "displayName": "Pay", "requestSchema": {"type": "object"}}, on_hold
    )
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    result = permit.request_action("Payment.Issue", {"vendorCode": "V-1"}, idempotency_key="payment-key-1")

    assert result.decision is Decision.ALLOW and result.status == "FAILED" and result.outcome is Outcome.FAILED
    assert result.reason_code == "VENDOR_ON_HOLD" and result.receipt is None
    with pytest.raises(ExecutionFailed) as caught:
        result.raise_for_outcome()
    assert caught.value.reason_code == "VENDOR_ON_HOLD"


# ---------------------------------------------------------------- approvals


def test_wait_for_outcome_sees_the_approval(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    pending = permit.request_action("Refund.Issue", refund(750), idempotency_key="approval-key-1")
    sleeps.hook = lambda seconds: gateway.approve(pending) if len(sleeps) == 2 else None

    final = permit.wait_for_outcome(pending, timeout=60, poll_interval=1)

    assert final.executed and final.decision is Decision.REQUIRE_APPROVAL and final.status == "SUCCEEDED"
    assert final.receipt is not None and final.receipt.kind == "EXECUTION" and final.target_resource_id == "RF-000001"
    assert final.reason_code == "POLICY_REQUIRE_APPROVAL" and final.approval_request_id == pending.approval_request_id
    assert final.payload_hash_verified is True
    assert sleeps == [1, 1.5]  # the interval grows between polls


def test_wait_for_outcome_by_id_and_when_already_final(
    gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps
) -> None:
    done = permit.request_action("Refund.Issue", refund(100), idempotency_key="approval-key-2")
    assert permit.wait_for_outcome(done) is done and sleeps == []
    by_id = permit.wait_for_outcome(done.action_request_id or "")
    assert by_id.executed and sleeps == []


def test_wait_for_outcome_returns_the_pending_state_at_timeout(
    gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps
) -> None:
    now = [0.0]
    permit._clock = lambda: now[0]
    sleeps.hook = lambda seconds: now.__setitem__(0, now[0] + seconds)
    pending = permit.request_action("Refund.Issue", refund(750), idempotency_key="approval-key-3")

    still = permit.wait_for_outcome(pending, timeout=10, poll_interval=4, max_poll_interval=5)

    assert still.pending_approval and not still.terminal
    assert sleeps == [4, 5, 1] and sum(sleeps) == 10  # never sleeps past the deadline


def test_reject_and_expiry(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    rejected = permit.request_action("Refund.Issue", refund(750), idempotency_key="approval-key-4")
    assert gateway.reject(rejected)["outcome"] == "Rejected"
    assert permit.wait_for_outcome(rejected, timeout=5).outcome is Outcome.REJECTED

    expired = permit.request_action("Refund.Issue", refund(800), idempotency_key="approval-key-5")
    gateway.expire_approvals()
    # As on the real gateway, an approval is only marked expired when someone opens it.
    assert permit.get_status(expired.action_request_id or "").pending_approval
    assert gateway.approve(expired)["outcome"] == "Expired"
    assert permit.get_status(expired.action_request_id or "").outcome is Outcome.EXPIRED
    assert gateway.executions == []


def test_execute_returns_only_an_executed_result(
    gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps
) -> None:
    assert permit.execute("Refund.Issue", refund(100), idempotency_key="execute-key-1").executed

    with pytest.raises(ActionDenied) as denied:
        permit.execute("Refund.Issue", refund(9000), idempotency_key="execute-key-2")
    assert denied.value.reason_code == "POLICY_DENY"

    with pytest.raises(ApprovalPending) as waiting:
        permit.execute("Refund.Issue", refund(750), idempotency_key="execute-key-3", wait_timeout=0)
    assert waiting.value.result.action_request_id and sleeps == []

    sleeps.hook = lambda seconds: gateway.approve(waiting.value.result)
    approved = permit.execute("Refund.Issue", refund(750), idempotency_key="execute-key-3", wait_timeout=30)
    assert approved.executed and len(gateway.executions) == 2

    sleeps.hook = lambda seconds: gateway.reject(gateway.pending_approvals()[0]["approvalRequestId"])
    with pytest.raises(ApprovalRejected):
        permit.execute("Refund.Issue", refund(760), idempotency_key="execute-key-4", wait_timeout=30)

    def expire(seconds: float) -> None:
        gateway.expire_approvals()
        gateway.approve(gateway.pending_approvals()[0]["approvalRequestId"])

    sleeps.hook = expire
    with pytest.raises(ApprovalExpired):
        permit.execute("Refund.Issue", refund(770), idempotency_key="execute-key-5", wait_timeout=30)
    assert len(gateway.executions) == 2


def test_initiating_user_cannot_approve_their_own_request(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    pending = permit.request_action(
        "Refund.Issue", refund(750), idempotency_key="sod-key-1", initiating_user_id="sara@example.com"
    )
    assert gateway.approve(pending, approver="Sara <SARA@example.com>")["outcome"] == "SeparationOfDuties"
    assert gateway.approve(pending, approver="omar@example.com")["outcome"] == "Executed"


# ---------------------------------------------------------------- status reads


def test_get_status(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    created = permit.request_action("Refund.Issue", refund(100), idempotency_key="status-key-1")
    status = permit.get_status(created.action_request_id or "")
    assert status.executed and status.action_request_id == created.action_request_id
    assert status.receipt is not None and status.payload_hash == created.payload_hash
    assert status.reason_code is None and status.result is None  # the status body carries neither

    with pytest.raises(NotFoundError) as missing:
        permit.get_status(str(uuid.uuid4()))
    assert missing.value.status_code == 404 and missing.value.code == "NOT_FOUND" and missing.value.trace_id
    with pytest.raises(ConfigurationError):
        permit.get_status("not-a-uuid")


# ---------------------------------------------------------------- identity


def test_token_mode() -> None:
    gateway = FakeGateway(agents=[AGENT], tokens={"good-token": AGENT, "orphan-token": "never-registered"})
    calls = []

    def provider() -> str:
        calls.append(1)
        return "good-token"

    with gateway.client(AGENT, token=provider) as permit:
        created = permit.request_action("Refund.Issue", refund(), idempotency_key="token-key-1")
        assert created.executed
        assert permit.get_status(created.action_request_id or "").executed
        assert permit.list_actions()
    assert len(calls) == 3  # asked for the current token on every request
    assert all(call.headers["authorization"] == "Bearer good-token" for call in gateway.calls)

    with gateway.client(AGENT) as anonymous, pytest.raises(AuthenticationError) as rejected:
        anonymous.request_action("Refund.Issue", refund(), idempotency_key="token-key-2")
    # API Management answers in its own shape, not problem+json; it is still read.
    assert rejected.value.status_code == 401 and "Access denied" in (rejected.value.detail or "")

    with gateway.client("someone-else", token="good-token") as spoof:
        mismatch = spoof.request_action("Refund.Issue", refund(), idempotency_key="token-key-3")
    assert mismatch.denied and mismatch.reason_code == "AGENT_IDENTITY_MISMATCH"

    with gateway.client("never-registered", token="orphan-token") as orphan:
        assert (
            orphan.request_action("Refund.Issue", refund(), idempotency_key="token-key-4").reason_code
            == "AGENT_NOT_REGISTERED"
        )


@pytest.mark.parametrize("token", ["", "   ", lambda: "", lambda: None])
def test_an_empty_token_is_an_error_not_an_anonymous_call(gateway: FakeGateway, token: Any) -> None:
    with gateway.client(AGENT, token=token) as permit, pytest.raises(ConfigurationError):
        permit.request_action("Refund.Issue", refund(), idempotency_key="empty-token-1")
    assert gateway.calls == []


def test_an_async_token_provider_is_refused_by_the_blocking_client(gateway: FakeGateway) -> None:
    async def provider() -> str:
        return "token"

    with gateway.client(AGENT, token=provider) as permit, pytest.raises(ConfigurationError):
        permit.request_action("Refund.Issue", refund(), idempotency_key="async-token-1")


# ---------------------------------------------------------------- fail closed


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'"ALLOW"', b'{"decision":"ALLOW"}', b"{}"])
def test_an_unreadable_success_is_not_permission(body: bytes) -> None:
    with (
        AgentPermitClient("http://x", agent_id=AGENT, transport=canned(200, body)) as permit,
        pytest.raises(ProtocolError),
    ):
        permit.request_action("Refund.Issue", refund(), idempotency_key="garbage-key-1")


def test_an_unknown_decision_is_not_permission() -> None:
    body = {"decision": "PERMIT", "status": "SUCCEEDED", "actionId": "Refund.Issue", "agentId": AGENT}
    with AgentPermitClient("http://x", agent_id=AGENT, transport=canned(200, body)) as permit:
        result = permit.request_action("Refund.Issue", refund(), idempotency_key="unknown-decision-1")
        assert result.outcome is Outcome.UNKNOWN and not result.executed
        with pytest.raises(ProtocolError):
            permit.execute("Refund.Issue", refund(), idempotency_key="unknown-decision-1")


def test_redirects_are_not_followed() -> None:
    transport = canned(307, b"", {"Location": "http://elsewhere/api/actions/request"})
    with AgentPermitClient("http://x", agent_id=AGENT, token="secret", transport=transport) as permit:
        with pytest.raises(GatewayError) as caught:
            permit.request_action("Refund.Issue", refund(), idempotency_key="redirect-key-1")
    assert caught.value.status_code == 307


def test_malformed_request_reported_by_the_gateway() -> None:
    problem = {
        "type": "https://agentpermit.dev/errors/validation",
        "title": "Invalid action request",
        "status": 400,
        "detail": "correlationId must be a valid UUID when supplied.",
        "code": "VALIDATION",
        "traceId": "00-abc-01",
        "errors": {"correlationId": ["bad"]},
    }
    with AgentPermitClient("http://x", agent_id=AGENT, transport=canned(400, problem)) as permit:
        with pytest.raises(RequestRejected) as caught:
            permit.request_action("Refund.Issue", refund(), idempotency_key="rejected-key-1")
    error = caught.value
    assert (error.status_code, error.code, error.title, error.trace_id) == (
        400,
        "VALIDATION",
        "Invalid action request",
        "00-abc-01",
    )
    assert error.errors == {"correlationId": ["bad"]} and "correlationId" in str(error)


def test_non_json_error_bodies_are_still_reported() -> None:
    with AgentPermitClient("http://x", agent_id=AGENT, transport=canned(403, b"<html>Forbidden</html>")) as permit:
        with pytest.raises(AuthenticationError) as caught:
            permit.request_action("Refund.Issue", refund(), idempotency_key="html-key-1")
    assert "Forbidden" in (caught.value.detail or "")


def test_payload_hash_mismatch_can_be_made_fatal(gateway: FakeGateway) -> None:
    def tamper(request: httpx.Request) -> httpx.Response:
        status, _, body = gateway.handle(request.method, request.url.path, dict(request.headers), request.content)
        payload = json.loads(body)
        payload["payloadHash"] = "00" * 32
        return httpx.Response(status, json=payload)

    lenient = AgentPermitClient(gateway.base_url, agent_id=AGENT, transport=httpx.MockTransport(tamper))
    assert (
        lenient.request_action("Refund.Issue", refund(), idempotency_key="tamper-key-1").payload_hash_verified is False
    )
    strict = AgentPermitClient(
        gateway.base_url, agent_id=AGENT, transport=httpx.MockTransport(tamper), verify_payload_hash=True
    )
    with pytest.raises(ProtocolError):
        strict.request_action("Refund.Issue", refund(), idempotency_key="tamper-key-2")


# ---------------------------------------------------------------- the catalog


def test_list_actions() -> None:
    gateway = FakeGateway(agents=[AGENT], actions=[REFUND_ACTION])
    gateway.register_action(
        {
            "actionId": "Vendor.Lookup",
            "displayName": "Look up a vendor",
            "requestSchema": {
                "type": "object",
                "required": ["vendorCode"],
                "properties": {"vendorCode": {"type": "string"}},
            },
        }
    )
    with gateway.client(AGENT) as permit:
        actions = permit.list_actions()
        assert [a.action_id for a in actions] == ["Refund.Issue", "Vendor.Lookup"]
        refund_spec = actions[0]
        assert refund_spec.description == "Issue Refund" and refund_spec.tool_name == "Refund_Issue"
        # the transport-level idempotencyKey is not one of the action's parameters
        assert "idempotencyKey" not in refund_spec.parameters_schema["properties"]
        assert refund_spec.required == ("customerId", "amount", "currency", "reason")
        assert refund_spec.validate(refund()) == [] and refund_spec.validate(refund(currency="USD")) != []

        assert [a.action_id for a in permit.list_actions(only=["vendor.lookup", "Refund.Issue"])] == [
            "Vendor.Lookup",
            "Refund.Issue",
        ]
        with pytest.raises(LookupError, match=r"Payment\.Issue"):
            permit.list_actions(only=["Refund.Issue", "Payment.Issue"])
