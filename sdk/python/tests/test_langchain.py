"""Governed tools for LangChain: schema, idempotency, and what the model is told."""

from __future__ import annotations

import json
from typing import Any

import pytest

from conftest import AGENT, Sleeps, refund

pytest.importorskip("langchain_core")

from langchain_core.messages import ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from agentpermit import AgentPermitClient, ConfigurationError, TransportError
from agentpermit.integrations.langchain import (
    KeyContext,
    action_status_tool,
    agoverned_tools,
    governed_tool,
    governed_tools,
)
from agentpermit.testing import FakeGateway


def call(tool: Any, args: dict[str, Any], call_id: str = "call_1", thread: str | None = "thread-1") -> ToolMessage:
    config = {"configurable": {"thread_id": thread}} if thread else {}
    message = tool.invoke({"type": "tool_call", "name": tool.name, "id": call_id, "args": args}, config=config)
    assert isinstance(message, ToolMessage)
    return message


def body(message: ToolMessage) -> dict[str, Any]:
    return json.loads(str(message.content))


def keys(gateway: FakeGateway) -> list[str]:
    return [c.body["idempotencyKey"] for c in gateway.calls if c.path == "/api/actions/request"]


# ---------------------------------------------------------------- what the model sees


def test_tool_name_and_schema_are_model_safe(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    spec = convert_to_openai_tool(tool)["function"]

    assert tool.name == "Refund_Issue" and spec["name"] == "Refund_Issue"  # dots are rejected by model APIs
    assert "Refund.Issue" in tool.description and "executed" in tool.description
    assert tool.metadata == {"agentpermit_action_id": "Refund.Issue"}
    parameters = spec["parameters"]
    # the action's own schema, property for property - and none of the plumbing
    assert parameters["properties"] == {
        "customerId": {"type": "string", "minLength": 1, "maxLength": 100},
        "amount": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000000},
        "currency": {"type": "string", "const": "AED"},
        "reason": {"type": "string", "minLength": 3, "maxLength": 1000},
    }
    assert parameters["required"] == ["customerId", "amount", "currency", "reason"]
    assert "idempotencyKey" not in json.dumps(spec) and "tool_call_id" not in json.dumps(spec)


def test_optional_parameters_are_optional_and_omitted(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    gateway.register_action(
        {
            "actionId": "Ticket.Update",
            "displayName": "Update a ticket",
            "requestSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["ticketId"],
                "properties": {
                    "ticketId": {"type": "string"},
                    "note": {"type": "string", "description": "What changed"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "assignee": {"type": ["string", "null"], "description": "null clears the assignee"},
                },
            },
        }
    )
    (tool,) = governed_tools(permit, ["Ticket.Update"])
    parameters = convert_to_openai_tool(tool)["function"]["parameters"]
    assert parameters["required"] == ["ticketId"]  # on every supported langchain-core
    assert parameters["properties"]["note"]["type"] == "string"
    assert parameters["properties"]["note"]["description"] == "What changed"

    def sent() -> Any:
        return gateway.calls[-1].body["parameters"]

    assert body(call(tool, {"ticketId": "T-1"}))["status"] == "executed"
    assert sent() == {"ticketId": "T-1"}  # what the model left out stays out; it never becomes null
    assert body(call(tool, {"ticketId": "T-1", "tags": ["a", "b"]}, call_id="call_2"))["status"] == "executed"
    assert sent() == {"ticketId": "T-1", "tags": ["a", "b"]}

    # A null for an optional argument means "nothing to say" - unless the schema gives null a meaning.
    assert (
        body(call(tool, {"ticketId": "T-1", "note": None, "assignee": None}, call_id="call_3"))["status"] == "executed"
    )
    assert sent() == {"ticketId": "T-1", "assignee": None}

    # A null for a required argument is a mistake, and is reported rather than sent.
    bad = body(call(tool, {"ticketId": None, "tags": ["a", 2]}, call_id="call_4"))
    assert bad["status"] == "not_sent"
    assert bad["problems"] == ["$.ticketId: expected string but got null", "$.tags[1]: expected string but got number"]


def test_actions_that_allow_extra_properties_pass_them_through(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    gateway.register_action(
        {"actionId": "Note.Add", "requestSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}
    )
    (tool,) = governed_tools(permit, ["Note.Add"])
    assert body(call(tool, {"text": "hi", "anything": {"else": 1}}))["status"] == "executed"
    assert gateway.calls[-1].body["parameters"] == {"text": "hi", "anything": {"else": 1}}


# ---------------------------------------------------------------- outcomes as tool answers


def test_executed(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    message = call(tool, refund(100))
    answer = body(message)

    assert answer["status"] == "executed" and answer["action"] == "Refund.Issue"
    assert answer["targetResourceId"] == "RF-000001" and answer["receiptNumber"].startswith("RCPT-")
    assert answer["result"]["refundId"] == "RF-000001"
    assert message.tool_call_id == "call_1" and message.artifact["outcome"] == "executed"
    assert message.artifact["payloadHashVerified"] is True
    json.dumps(message.artifact)  # the artifact must survive a checkpoint


def test_denied_tells_the_model_not_to_retry(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    answer = body(call(tool, refund(9000)))

    assert answer["status"] == "denied" and answer["reasonCode"] == "POLICY_DENY"
    assert (
        "2000" in answer["reason"]
        and "NOT happen" in answer["message"]
        and "Do not call the tool again" in answer["message"]
    )
    assert "actionRequestId" not in answer and gateway.executions == []


def test_integer_and_decimal_amounts_reach_the_gateway_unchanged(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    call(tool, refund(100), call_id="call_int")
    assert b'"amount":100,' in gateway.calls[-1].raw_body  # not 100.0: the number text is hashed
    call(tool, refund(100.5), call_id="call_float")
    assert b'"amount":100.5,' in gateway.calls[-1].raw_body
    call(tool, refund(100.0), call_id="call_whole_float")
    assert b'"amount":100.0,' in gateway.calls[-1].raw_body


def test_invalid_arguments_are_corrected_locally_not_denied_by_the_gateway(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    before = len(gateway.calls)
    answer = body(call(tool, refund("750", currency="USD")))

    assert answer["status"] == "not_sent"
    assert answer["problems"] == ["$.amount: expected number but got string", "$.currency: must be exactly 'AED'"]
    assert "nothing was sent" in answer["message"]
    # Nothing reached the gateway, so the model's slip was not recorded as a denial against the agent.
    assert len(gateway.calls) == before and gateway.receipts == []


def test_missing_and_unexpected_arguments_are_rejected_by_the_tool_schema(
    permit: AgentPermitClient, gateway: FakeGateway
) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    before = len(gateway.calls)
    incomplete = refund(100)
    del incomplete["reason"]
    with pytest.raises(Exception, match="reason"):
        call(tool, incomplete)
    with pytest.raises(Exception, match="discount"):
        call(tool, refund(100, discount=5))
    assert len(gateway.calls) == before


def test_a_governed_tool_needs_a_real_tool_call(permit: AgentPermitClient) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    # Without a tool-call id there is no caller-owned key, so there is no call.
    with pytest.raises(ValueError, match="ToolCall"):
        tool.invoke(refund(100))


# ---------------------------------------------------------------- approvals


def test_on_approval_return(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])  # the default
    status_tool = action_status_tool(permit)
    answer = body(call(tool, refund(750)))

    assert answer["status"] == "pending_approval" and "NOT happened yet" in answer["message"]
    assert sleeps == [] and gateway.executions == []
    request_id = answer["actionRequestId"]
    check = {"type": "tool_call", "name": status_tool.name, "id": "call_s", "args": {"actionRequestId": request_id}}
    assert body(status_tool.invoke(check))["status"] == "pending_approval"
    gateway.approve(request_id)
    after = status_tool.invoke(check)
    assert body(after)["status"] == "executed" and body(after)["targetResourceId"] == "RF-000001"
    assert after.artifact["actionRequestId"] == request_id
    assert status_tool.name == "AgentPermit_GetActionStatus" and len(gateway.executions) == 1


def test_on_approval_wait(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"], on_approval="wait", approval_timeout=30, poll_interval=1)
    sleeps.hook = lambda seconds: gateway.approve(gateway.pending_approvals()[0]["approvalRequestId"])
    assert body(call(tool, refund(750)))["status"] == "executed"

    sleeps.hook = lambda seconds: gateway.reject(gateway.pending_approvals()[0]["approvalRequestId"])
    rejected = body(call(tool, refund(760), call_id="call_2"))
    assert rejected["status"] == "rejected" and "declined" in rejected["message"]
    assert len(gateway.executions) == 1


def test_on_approval_wait_times_out_as_pending(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    now = [0.0]
    permit._clock = lambda: now[0]
    sleeps.hook = lambda seconds: now.__setitem__(0, now[0] + seconds)
    (tool,) = governed_tools(permit, ["Refund.Issue"], on_approval="wait", approval_timeout=5, poll_interval=2)
    assert body(call(tool, refund(750)))["status"] == "pending_approval"
    assert sum(sleeps) == 5


# ---------------------------------------------------------------- idempotency keys


def test_the_same_tool_call_always_uses_the_same_key(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    first = call(tool, refund(100), call_id="call_A", thread="thread-1")
    again = call(tool, refund(100), call_id="call_A", thread="thread-1")

    assert keys(gateway)[0] == keys(gateway)[1]
    assert again.artifact["replayed"] is True and again.artifact["actionRequestId"] == first.artifact["actionRequestId"]
    assert len(gateway.executions) == 1  # re-running a node does not refund twice


def test_different_calls_threads_and_namespaces_get_different_keys(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    (tool,) = governed_tools(permit, ["Refund.Issue"])
    (other_app,) = governed_tools(permit, ["Refund.Issue"], key_namespace="billing-prod")
    call(tool, refund(100), call_id="call_A", thread="thread-1")
    call(tool, refund(100), call_id="call_B", thread="thread-1")
    call(tool, refund(100), call_id="call_A", thread="thread-2")
    call(other_app, refund(100), call_id="call_A", thread="thread-1")
    call(tool, refund(100), call_id="call_A", thread=None)

    assert len(set(keys(gateway))) == 5 and len(gateway.executions) == 5
    assert all(8 <= len(key) <= 200 for key in keys(gateway))


def test_custom_key_and_initiating_user(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    seen: list[KeyContext] = []

    def key_for(context: KeyContext) -> str:
        seen.append(context)
        return f"order-{context.parameters['customerId']}-{context.tool_call_id}"

    tool = governed_tool(
        permit,
        permit.list_actions(only=["Refund.Issue"])[0],
        name="issue_refund",
        description="Refund a customer",
        idempotency_key_fn=key_for,
        initiating_user_fn=lambda config: config["configurable"].get("user"),
    )
    config = {"configurable": {"thread_id": "t-9", "user": "sara@example.com"}}
    tool.invoke({"type": "tool_call", "name": "issue_refund", "id": "call_7", "args": refund(750)}, config=config)

    sent = gateway.calls[-1].body
    assert sent["idempotencyKey"] == "order-CUST-1-call_7" and sent["initiatingUserId"] == "sara@example.com"
    assert (seen[0].action_id, seen[0].thread_id, seen[0].tool_call_id) == ("Refund.Issue", "t-9", "call_7")
    assert tool.name == "issue_refund" and tool.description.startswith("Refund a customer")
    # ...and the gateway holds the requester to separation of duties
    approval_id = gateway.pending_approvals()[0]["approvalRequestId"]
    assert gateway.approve(approval_id, approver="sara@example.com")["outcome"] == "SeparationOfDuties"


# ---------------------------------------------------------------- building tools


def test_building_tools_validates_its_inputs(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    with pytest.raises(ConfigurationError):
        governed_tools(permit, [])
    with pytest.raises(LookupError):
        governed_tools(permit, ["Refund.Issue", "Nope.Action"])
    with pytest.raises(ConfigurationError):
        governed_tools(permit, ["Refund.Issue"], on_approval="ignore")
    gateway.register_action({"actionId": "Refund_Issue", "requestSchema": {"type": "object"}})
    with pytest.raises(ConfigurationError, match="both map to the tool name"):
        governed_tools(permit, ["Refund.Issue", "Refund_Issue"])
    gateway.register_action(
        {
            "actionId": "Odd.Action",
            "requestSchema": {"type": "object", "properties": {"tool_call_id": {"type": "string"}}},
        }
    )
    with pytest.raises(ConfigurationError, match="reserves"):
        governed_tools(permit, ["Odd.Action"])
    spec = permit.list_actions(only=["Refund.Issue"])[0]
    assert [t.name for t in governed_tools(permit, [spec])] == ["Refund_Issue"]  # specs need no lookup


def test_infrastructure_failures_are_raised_not_reported_as_an_outcome(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    import httpx

    (tool,) = governed_tools(permit, ["Refund.Issue"])
    gateway.fail_next(3, exception=httpx.ConnectError("down"))
    with pytest.raises(TransportError):
        call(tool, refund(100))


# ---------------------------------------------------------------- async


async def test_async_tools(gateway: FakeGateway) -> None:
    async with gateway.async_client(AGENT) as permit:
        (tool,) = await agoverned_tools(permit, ["Refund.Issue"])
        status_tool = action_status_tool(permit)
        config = {"configurable": {"thread_id": "async-thread"}}

        async def acall(amount: Any, call_id: str) -> ToolMessage:
            return await tool.ainvoke(
                {"type": "tool_call", "name": tool.name, "id": call_id, "args": refund(amount)}, config=config
            )

        assert body(await acall(100, "c1"))["status"] == "executed"
        assert body(await acall(9000, "c2"))["status"] == "denied"
        pending = await acall(750, "c3")
        assert body(pending)["status"] == "pending_approval"
        assert (await acall(100, "c1")).artifact["replayed"] is True
        gateway.approve(pending.artifact["actionRequestId"])
        checked = await status_tool.ainvoke(
            {
                "type": "tool_call",
                "name": status_tool.name,
                "id": "c4",
                "args": {"actionRequestId": pending.artifact["actionRequestId"]},
            }
        )
        assert body(checked)["status"] == "executed"
        assert body(await acall("oops", "c5"))["status"] == "not_sent"
    assert len(gateway.executions) == 2
