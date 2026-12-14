"""Every catalogue action as a LangChain tool: what a model is offered, and what it is told."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

pytest.importorskip("langchain_core")

from langchain_core.messages import ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from agentpermit import AgentPermitClient
from agentpermit.integrations.langchain import agoverned_tools, governed_tools
from agentpermit.testing import FakeGateway, catalog

AGENT = "catalog-agent"
ALL = catalog.definitions()
IDS = [str(item["actionId"]) for item in ALL]
SAMPLE_POLICY = catalog.sample_policy()
# The model APIs' rule for a function name; a dotted action id does not pass it.
MODEL_SAFE_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# What each action gets from the sample policy when asked with its sample parameters.
ALLOWED_AT_ONCE = {"Refund.Issue", "Vendor.Lookup", "Invoice.Lookup", "Invoice.Approve", "Payment.Issue"}


def call(tool: Any, args: dict[str, Any], call_id: str = "call_1") -> ToolMessage:
    request = {"type": "tool_call", "name": tool.name, "id": call_id, "args": args}
    message = tool.invoke(request, config={"configurable": {"thread_id": "thread-1"}})
    assert isinstance(message, ToolMessage)
    return message


def body(message: ToolMessage) -> dict[str, Any]:
    answer: dict[str, Any] = json.loads(str(message.content))
    return answer


def expected_status(definition: dict[str, Any]) -> str:
    if definition["actionId"] in ALLOWED_AT_ONCE:
        return "executed"
    if definition["actionId"] == "Vendor.UpdateBankDetails":
        return "pending_approval"
    return "executed" if catalog.consequence_tier(definition) in ("LOW", "MEDIUM") else "pending_approval"


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)


@pytest.fixture
def permit(gateway: FakeGateway) -> Any:
    with gateway.client(AGENT) as client:
        yield client


def test_every_action_becomes_a_model_safe_tool(permit: AgentPermitClient) -> None:
    tools = governed_tools(permit, IDS)
    assert [tool.metadata["agentpermit_action_id"] for tool in tools] == IDS  # in the order asked for

    names = [tool.name for tool in tools]
    assert len(set(names)) == len(names) and all(MODEL_SAFE_NAME.match(name) for name in names)
    for tool, definition in zip(tools, ALL, strict=True):
        function = convert_to_openai_tool(tool)["function"]
        assert function["name"] == tool.name == definition["actionId"].replace(".", "_")
        assert definition["actionId"] in tool.description and definition["displayName"] in tool.description
        # The action's own schema, property for property, and none of the plumbing.
        schema = definition["requestSchema"]
        offered = function["parameters"]["properties"]
        assert list(offered) == list(schema["properties"]), definition["actionId"]
        # The same names are required; a model reads them in the order the parameters are listed.
        assert sorted(function["parameters"]["required"]) == sorted(schema["required"]), definition["actionId"]
        for name, described in schema["properties"].items():
            if name in schema["required"]:
                assert offered[name] == described, (definition["actionId"], name)
            else:  # an optional parameter may be left out, which the tool schema says with a null default
                assert offered[name] == {**described, "default": None}, (definition["actionId"], name)


@pytest.mark.parametrize("domain", list(catalog.domains()))
def test_tools_for_one_domain(permit: AgentPermitClient, gateway: FakeGateway, domain: str) -> None:
    wanted = catalog.action_ids(domain=domain)
    tools = governed_tools(permit, wanted)
    assert [tool.metadata["agentpermit_action_id"] for tool in tools] == wanted
    # One catalogue read, however many tools were built.
    assert [request.path for request in gateway.calls] == ["/mcp"]


@pytest.mark.parametrize("definition", ALL, ids=IDS)
def test_each_tool_reports_what_the_gateway_decided(
    permit: AgentPermitClient, gateway: FakeGateway, definition: dict[str, Any]
) -> None:
    action_id = definition["actionId"]
    parameters = catalog.sample_parameters(definition)
    (tool,) = governed_tools(permit, [action_id])

    answer = body(call(tool, parameters))
    assert answer["action"] == action_id and answer["status"] == expected_status(definition), answer
    sent = next(request for request in gateway.calls if request.path == "/api/actions/request")
    assert sent.body["actionId"] == action_id and sent.body["parameters"] == parameters
    if answer["status"] == "executed":
        assert answer["receiptNumber"] and answer["targetResourceId"]
        assert gateway.executions == [(action_id, parameters)]
    else:
        assert answer["reasonCode"] == "POLICY_REQUIRE_APPROVAL" and answer["actionRequestId"]
        assert "NOT" in answer["message"] and gateway.executions == []

    # The same tool call again (a graph re-running a node) is the same request, not a second one.
    assert body(call(tool, parameters))["status"] == answer["status"]
    assert len(gateway.executions) <= 1

    # A value of the wrong kind is stopped before it reaches the gateway.
    first = definition["requestSchema"]["required"][0]
    wrong = [parameters[first]] if not isinstance(parameters[first], list) else "x"
    requests_before = len(gateway.calls)
    refused = body(call(tool, {**parameters, first: wrong}, call_id="call_2"))
    assert refused["status"] == "not_sent" and refused["problems"][0].startswith(f"$.{first}: expected ")
    assert len(gateway.calls) == requests_before


async def test_async_tools_cover_the_catalogue_too(gateway: FakeGateway) -> None:
    async with gateway.async_client(AGENT) as apermit:
        tools = await agoverned_tools(apermit, catalog.action_ids(domain="Healthcare"))
        assert [tool.name for tool in tools] == ["MedicalRecord_Access", "MedicalRecord_Release", "Prescription_Issue"]
        statuses = []
        for index, tool in enumerate(tools):
            action_id = tool.metadata["agentpermit_action_id"]
            request = {
                "type": "tool_call",
                "name": tool.name,
                "id": f"call_{index}",
                "args": catalog.sample_parameters(action_id),
            }
            message = await tool.ainvoke(request, config={"configurable": {"thread_id": "thread-1"}})
            statuses.append(body(message)["status"])
    # A record access is HIGH, a release and a prescription are CRITICAL: a person decides all three.
    assert statuses == ["pending_approval"] * 3 and gateway.executions == []
