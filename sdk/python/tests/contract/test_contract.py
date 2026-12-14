"""The gateway contract the SDK depends on.

Every assertion here is something the client or the LangGraph adapter relies on. The
file runs against the test double by default and against a real gateway when
``AGENTPERMIT_TEST_GATEWAY_URL`` is set (see ``conftest.py``).
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest

from agentpermit import Decision, IdempotencyKeyConflict, NotFoundError, Outcome, RequestRejected, payload_hash
from agentpermit._core import error_from_response

from .conftest import Backend, key, refund

# ---------------------------------------------------------------- decisions


def test_allow_executes_and_is_evidenced(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    result = permit.request_action("Refund.Issue", refund(100), idempotency_key=key("allow"))

    assert result.decision is Decision.ALLOW and result.status == "SUCCEEDED" and result.outcome is Outcome.EXECUTED
    assert result.reason_code == "POLICY_ALLOW" and result.enforcement_mode == "ENFORCED"
    assert result.policy_code and result.policy_version
    assert result.action_id == "Refund.Issue" and result.action_request_id and result.correlation_id
    assert not result.replayed and result.approval_request_id is None
    assert (result.target_resource_id or "").startswith("RF-")
    assert isinstance(result.result, dict) and result.result["refundId"] == result.target_resource_id
    assert result.receipt is not None and result.receipt.kind == "EXECUTION"
    assert result.receipt.execution_status == "Succeeded" and result.receipt.receipt_number
    assert result.receipt.receipt_hash and len(result.receipt.receipt_hash) == 64
    assert result.receipt.created_at is not None and result.evaluated_at is not None

    status = permit.get_status(result.action_request_id)
    assert status.outcome is Outcome.EXECUTED and status.decision is Decision.ALLOW
    assert status.receipt is not None and status.receipt.receipt_id == result.receipt.receipt_id
    assert status.payload_hash == result.payload_hash


def test_deny_is_evidenced_and_nothing_runs(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    result = permit.request_action("Refund.Issue", refund(3000), idempotency_key=key("deny"))

    assert result.decision is Decision.DENY and result.status == "DENIED" and result.outcome is Outcome.DENIED
    assert result.reason_code == "POLICY_DENY" and result.reason
    assert result.receipt is not None and result.receipt.kind == "DECISION"
    assert result.receipt.execution_status == "NotExecuted" and result.result is None
    assert permit.get_status(result.action_request_id or "").outcome is Outcome.DENIED


def test_require_approval_then_approve(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    pending = permit.request_action("Refund.Issue", refund(750), idempotency_key=key("approve"))

    assert pending.decision is Decision.REQUIRE_APPROVAL and pending.status == "AWAITING_APPROVAL"
    assert pending.outcome is Outcome.PENDING_APPROVAL and pending.reason_code == "POLICY_REQUIRE_APPROVAL"
    assert pending.approval_request_id and pending.result is None
    assert pending.receipt is not None and pending.receipt.kind == "DECISION"
    assert permit.get_status(pending.action_request_id or "").outcome is Outcome.PENDING_APPROVAL

    decided = backend.approve(pending)
    assert decided.status_code == 200 and decided.json()["outcome"] == "Executed"

    final = permit.wait_for_outcome(pending, timeout=20, poll_interval=0.2)
    # An approved request keeps REQUIRE_APPROVAL as its decision; the status is what moved.
    assert final.decision is Decision.REQUIRE_APPROVAL and final.status == "SUCCEEDED"
    assert final.outcome is Outcome.EXECUTED
    assert final.receipt is not None and final.receipt.kind == "EXECUTION"
    assert (final.target_resource_id or "").startswith("RF-")
    assert final.approval_request_id == pending.approval_request_id

    again = backend.approve(pending)
    assert again.status_code == 409 and again.json()["outcome"] == "AlreadyDecided"


def test_require_approval_then_reject(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    pending = permit.request_action("Refund.Issue", refund(800), idempotency_key=key("reject"))

    decided = backend.reject(pending)
    assert decided.status_code == 200 and decided.json()["outcome"] == "Rejected"

    final = permit.wait_for_outcome(pending, timeout=20, poll_interval=0.2)
    assert final.outcome is Outcome.REJECTED and final.status == "REJECTED"
    assert final.receipt is not None and final.receipt.kind == "DECISION"  # no execution receipt exists


def test_the_initiating_user_cannot_approve_their_own_request(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    pending = permit.request_action(
        "Refund.Issue", refund(900), idempotency_key=key("sod"), initiating_user_id="sara@example.com"
    )
    refused = backend.approve(pending, approver="Sara <sara@example.com>")
    assert refused.status_code == 403 and refused.json()["outcome"] == "SeparationOfDuties"
    assert backend.approve(pending, approver="omar@example.com").json()["outcome"] == "Executed"


# ---------------------------------------------------------------- idempotency


def test_replay_returns_the_same_request_and_runs_once(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    idempotency_key = key("replay")
    first = permit.request_action("Refund.Issue", refund(100), idempotency_key=idempotency_key)
    second = permit.request_action("Refund.Issue", refund(100), idempotency_key=idempotency_key)

    assert not first.replayed and second.replayed
    assert second.outcome is Outcome.EXECUTED and second.action_request_id == first.action_request_id
    assert first.receipt is not None and second.receipt is not None
    assert second.receipt.receipt_id == first.receipt.receipt_id
    assert second.target_resource_id == first.target_resource_id  # one refund, not two
    assert second.correlation_id == first.correlation_id  # the original request's, not the retry's


def test_replay_of_a_pending_request_reports_its_current_state(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    idempotency_key = key("replay-pending")
    pending = permit.request_action("Refund.Issue", refund(750), idempotency_key=idempotency_key)

    still = permit.request_action("Refund.Issue", refund(750), idempotency_key=idempotency_key)
    assert still.replayed and still.outcome is Outcome.PENDING_APPROVAL
    assert still.action_request_id == pending.action_request_id

    assert backend.approve(pending).status_code == 200
    # This is what lets a resumed agent ask again with the same key instead of keeping state.
    done = permit.request_action("Refund.Issue", refund(750), idempotency_key=idempotency_key)
    assert done.replayed and done.outcome is Outcome.EXECUTED
    assert done.receipt is not None and done.receipt.kind == "EXECUTION"
    assert (done.target_resource_id or "").startswith("RF-")


def test_a_reused_key_with_another_payload_is_denied_with_the_old_status(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    idempotency_key = key("mismatch")
    permit.request_action("Refund.Issue", refund(100), idempotency_key=idempotency_key)
    clash = permit.request_action("Refund.Issue", refund(120), idempotency_key=idempotency_key)

    assert clash.decision is Decision.DENY and clash.reason_code == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert clash.status == "SUCCEEDED"  # the earlier request's status: read the decision, not this
    assert clash.outcome is Outcome.DENIED


def test_the_spelling_of_a_number_is_part_of_the_payload(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    idempotency_key = key("number-text")
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key=idempotency_key).executed
    respelled = permit.request_action("Refund.Issue", refund(100.0), idempotency_key=idempotency_key)
    assert respelled.reason_code == "IDEMPOTENCY_PAYLOAD_MISMATCH"


def test_a_key_reused_for_another_action_replays_the_first_and_the_sdk_refuses_it(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    idempotency_key = key("other-action")
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key=idempotency_key).executed

    with pytest.raises(IdempotencyKeyConflict) as caught:
        permit.request_action("Refund.Reverse", refund(100), idempotency_key=idempotency_key)
    assert caught.value.recorded_action_id == "Refund.Issue"


def test_keys_are_private_to_the_agent(backend: Backend) -> None:
    idempotency_key = key("private")
    first = backend.client(backend.new_agent()).request_action(
        "Refund.Issue", refund(100), idempotency_key=idempotency_key
    )
    second = backend.client(backend.new_agent()).request_action(
        "Refund.Issue", refund(100), idempotency_key=idempotency_key
    )
    assert not second.replayed and second.action_request_id != first.action_request_id


# ---------------------------------------------------------------- the payload hash

PAYLOADS: list[dict[str, Any]] = [
    refund(100),
    refund(100.0),
    refund(100.5),
    refund(Decimal("100.50")),
    refund(0.1 + 0.2),
    refund(1e-7),
    refund(123456789012345678),
    {"b": 1, "a": 2, "C": 3, "_": 4, "aa": 5, "A": 6},
    {"nested": {"z": [1, 2.5, {"y": None, "x": True}], "a": False}, "list": [[], {}, [[]]]},
    {"text": 'quote " backslash \\ slash / tab \t newline \n return \r'},
    {"control": "bell \u0007 escape \u001b unit-separator \u001f delete \u007f"},
    {"unicode": "café مرحبا 日本語 \U0001f600"},
    {"é": 1, "e": 2, "\U0001f600": 3, "￿": 4, "z": 5},
    {"empty": "", "zero": 0, "negative": -12.75, "exponent": 1.5e16, "tiny": 5e-324},
    {},
]


@pytest.mark.parametrize("parameters", PAYLOADS, ids=lambda p: json.dumps(p, default=str)[:40])
def test_the_sdk_computes_the_same_payload_hash_as_the_gateway(backend: Backend, parameters: dict[str, Any]) -> None:
    # An unregistered caller is denied before policy, so this records an audit row and nothing else,
    # yet the answer still carries the hash the gateway computed for what it received.
    permit = backend.client(f"unregistered-{uuid.uuid4().hex[:12]}")
    result = permit.request_action("Hash.Check", parameters, idempotency_key=key("hash"))

    assert result.reason_code == "AGENT_NOT_REGISTERED"
    assert result.payload_hash == payload_hash(parameters)
    assert result.payload_hash_verified is True


# ---------------------------------------------------------------- denials before policy


def test_unregistered_agent(backend: Backend) -> None:
    permit = backend.client(f"unregistered-{uuid.uuid4().hex[:12]}")
    result = permit.request_action("Refund.Issue", refund(100), idempotency_key=key("unregistered"))
    assert result.outcome is Outcome.DENIED and result.reason_code == "AGENT_NOT_REGISTERED"
    assert result.receipt is None  # an anonymous caller cannot grow the receipt chain


def test_unknown_action_and_invalid_parameters(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    unknown = permit.request_action("Unknown.Action", refund(100), idempotency_key=key("unknown"))
    invalid = permit.request_action("Refund.Issue", refund(100, currency="USD"), idempotency_key=key("invalid"))

    assert unknown.outcome is Outcome.DENIED and unknown.reason_code == "UNKNOWN_ACTION"
    assert invalid.outcome is Outcome.DENIED and invalid.reason_code == "INVALID_PARAMETERS" and invalid.reason
    assert unknown.receipt is not None and unknown.receipt.kind == "DECISION"


def test_an_agent_that_keeps_being_denied_is_quarantined(backend: Backend) -> None:
    # The gateway's default deny-velocity breaker: 25 denials in a minute quarantines the agent.
    # This is why the SDK never retries a denial.
    agent = backend.new_agent("probing")
    permit = backend.client(agent)
    codes = [
        permit.request_action("Refund.Issue", refund(3000 + n), idempotency_key=key(f"probe{n}")).reason_code
        for n in range(27)
    ]
    assert codes[:25] == ["POLICY_DENY"] * 25
    assert codes[25:] == ["AGENT_QUARANTINED"] * 2
    # even a request that policy would allow is now refused...
    assert (
        permit.request_action("Refund.Issue", refund(10), idempotency_key=key("after")).reason_code
        == "AGENT_QUARANTINED"
    )
    # ...while another agent carries on.
    other = backend.client(backend.new_agent())
    assert other.request_action("Refund.Issue", refund(10), idempotency_key=key("bystander")).executed


# ---------------------------------------------------------------- errors


def test_a_malformed_envelope_is_http_400(backend: Backend) -> None:
    body = {"actionId": "Refund.Issue", "agentId": "anyone", "parameters": refund(100)}  # no idempotencyKey
    response = backend.http.post("/api/actions/request", json=body)
    assert response.status_code == 400

    error = error_from_response(response.status_code, response.content)
    assert isinstance(error, RequestRejected) and error.code == "VALIDATION"
    assert "idempotencyKey" in (error.detail or "") and error.trace_id


def test_status_of_an_unknown_request_is_404(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    with pytest.raises(NotFoundError) as caught:
        permit.get_status(str(uuid.uuid4()))
    assert caught.value.status_code == 404 and caught.value.code == "NOT_FOUND"


# ---------------------------------------------------------------- receipts


def test_receipts_are_chained(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    first = permit.request_action("Refund.Issue", refund(100), idempotency_key=key("chain1"))
    second = permit.request_action("Refund.Issue", refund(3000), idempotency_key=key("chain2"))

    assert first.receipt is not None and second.receipt is not None
    assert first.receipt.sequence_number is not None and second.receipt.sequence_number is not None
    assert second.receipt.sequence_number == first.receipt.sequence_number + 1
    assert second.receipt.previous_receipt_hash == first.receipt.receipt_hash
    assert second.receipt.receipt_hash != first.receipt.receipt_hash


# ---------------------------------------------------------------- the catalog (MCP)


def test_the_catalog_lists_actions_with_their_parameter_schemas(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    (spec,) = permit.list_actions(only=["Refund.Issue"])

    assert spec.action_id == "Refund.Issue" and spec.description and spec.tool_name == "Refund_Issue"
    assert spec.required == ("customerId", "amount", "currency", "reason")
    properties = spec.parameters_schema["properties"]
    assert set(properties) == {
        "customerId",
        "amount",
        "currency",
        "reason",
    }  # idempotencyKey is transport, not a parameter
    assert properties["currency"]["const"] == "AED" and properties["amount"]["type"] == "number"
    assert spec.validate(refund(100)) == []
    assert "Refund.Issue" in {a.action_id for a in permit.list_actions()}


def mcp(backend: Backend, method: str, params: Any = None) -> Any:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    response = backend.http.post("/mcp", json=message)
    assert response.status_code == 200, response.text
    return response.json()


def test_mcp_tools_call_runs_the_same_pipeline(backend: Backend) -> None:
    agent = backend.new_agent()
    arguments = {**refund(100), "agentId": agent, "idempotencyKey": key("mcp")}
    result = mcp(backend, "tools/call", {"name": "Refund.Issue", "arguments": arguments})["result"]

    assert result["isError"] is False
    governed = json.loads(result["content"][0]["text"])
    assert governed["decision"] == "ALLOW" and governed["status"] == "SUCCEEDED"
    # The same action through REST, with the same key, is the same request.
    replay = backend.client(agent).request_action(
        "Refund.Issue", refund(100), idempotency_key=arguments["idempotencyKey"]
    )
    assert replay.replayed and replay.action_request_id == governed["actionRequestId"]


def test_mcp_tool_names_are_dotted_and_agent_id_is_required_but_undeclared(backend: Backend) -> None:
    # Two things a generic MCP client trips over, and the reasons the SDK builds tools itself:
    tools = {t["name"]: t for t in mcp(backend, "tools/list")["result"]["tools"]}
    refund_tool = tools["Refund.Issue"]  # 1. a dot, which model function-calling APIs reject
    assert "agentId" not in refund_tool["inputSchema"]["properties"]
    assert "idempotencyKey" in refund_tool["inputSchema"]["required"]

    # 2. agentId must be passed as an argument although the schema does not declare it.
    arguments = {**refund(100), "idempotencyKey": key("mcp-no-agent")}
    result = mcp(backend, "tools/call", {"name": "Refund.Issue", "arguments": arguments})["result"]
    assert result["isError"] is True and "agentId is required" in result["content"][0]["text"]
