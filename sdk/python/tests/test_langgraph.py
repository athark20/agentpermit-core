"""Governed tools inside a LangGraph agent: pause for approval, resume, never act twice."""

from __future__ import annotations

import json
import warnings
from typing import Annotated, Any

import pytest

from conftest import AGENT, refund

pytest.importorskip("langgraph")

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from typing_extensions import TypedDict

from agentpermit.integrations.langchain import APPROVAL_INTERRUPT, agoverned_tools, governed_tools
from agentpermit.testing import FakeGateway


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


def scripted_model(state: State) -> dict[str, Any]:
    """A stand-in for a chat model: turn '100 750' into one refund tool call per amount."""
    last = state["messages"][-1]
    if isinstance(last, ToolMessage):
        answers = [m.content for m in state["messages"] if isinstance(m, ToolMessage)]
        return {"messages": [AIMessage(content=" | ".join(str(a) for a in answers))]}
    calls = []
    for index, token in enumerate(str(last.content).split()):
        amount: Any = float(token)
        amount = int(amount) if amount.is_integer() else amount
        calls.append(
            {
                "name": "Refund_Issue",
                "id": f"call_{len(state['messages'])}_{index}",
                "type": "tool_call",
                "args": refund(amount),
            }
        )
    return {"messages": [AIMessage(content="", tool_calls=calls)]}


def route(state: State) -> str:
    return "tools" if getattr(state["messages"][-1], "tool_calls", None) else END


def build(tools: list[Any]) -> Any:
    graph = StateGraph(State)
    graph.add_node("model", scripted_model)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", route, ["tools", END])
    graph.add_edge("tools", "model")
    return graph.compile(checkpointer=InMemorySaver())


def thread(name: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": name}}


def interrupts(output: dict[str, Any]) -> list[dict[str, Any]]:
    return [i.value for i in output.get("__interrupt__", [])]


def final(output: dict[str, Any]) -> list[dict[str, Any]]:
    assert "__interrupt__" not in output
    return [json.loads(part) for part in str(output["messages"][-1].content).split(" | ")]


@pytest.fixture
def app(gateway: FakeGateway) -> Any:
    permit = gateway.client(AGENT)
    permit._sleep = lambda seconds: None
    return build(governed_tools(permit, ["Refund.Issue"], on_approval="interrupt"))


def test_allowed_action_runs_straight_through(gateway: FakeGateway, app: Any) -> None:
    (answer,) = final(app.invoke({"messages": [HumanMessage("100")]}, thread("allow")))
    assert answer["status"] == "executed" and answer["targetResourceId"] == "RF-000001"
    assert len(gateway.executions) == 1


def test_denied_action_reaches_the_model_as_a_refusal(gateway: FakeGateway, app: Any) -> None:
    (answer,) = final(app.invoke({"messages": [HumanMessage("9000")]}, thread("deny")))
    assert answer["status"] == "denied" and answer["reasonCode"] == "POLICY_DENY"
    assert gateway.executions == []


def test_approval_pauses_the_graph_and_resume_continues_it(gateway: FakeGateway, app: Any) -> None:
    config = thread("approval")
    paused = app.invoke({"messages": [HumanMessage("750")]}, config)

    (waiting,) = interrupts(paused)
    assert waiting["type"] == APPROVAL_INTERRUPT and waiting["actionId"] == "Refund.Issue"
    assert waiting["parameters"] == refund(750) and waiting["approvalRequestId"] and waiting["actionRequestId"]
    assert gateway.executions == []
    assert app.get_state(config).next == ("tools",)  # checkpointed mid-run

    gateway.approve(waiting["approvalRequestId"], approver="omar@example.com")
    (answer,) = final(app.invoke(Command(resume="decided"), config))

    assert answer["status"] == "executed" and answer["targetResourceId"] == "RF-000001"
    assert gateway.executions == [("Refund.Issue", refund(750))]  # exactly once
    requests = [c for c in gateway.calls if c.path == "/api/actions/request"]
    assert len({c.body["idempotencyKey"] for c in requests}) == 1  # the re-run node asked about the same action


def test_resuming_cannot_approve_anything(gateway: FakeGateway, app: Any) -> None:
    config = thread("still-pending")
    first = interrupts(app.invoke({"messages": [HumanMessage("750")]}, config))[0]

    # Whatever an application resumes with, only the gateway's own record counts.
    for value in ("approved", True, {"approved": True, "approver": "me"}):
        again = interrupts(app.invoke(Command(resume=value), config))
        assert len(again) == 1 and again[0]["type"] == APPROVAL_INTERRUPT
        assert again[0]["actionRequestId"] == first["actionRequestId"]
    assert gateway.executions == [] and len(gateway.pending_approvals()) == 1

    gateway.approve(first["approvalRequestId"])
    assert final(app.invoke(Command(resume="check"), config))[0]["status"] == "executed"
    assert len(gateway.executions) == 1


def test_rejection_resumes_into_a_refusal(gateway: FakeGateway, app: Any) -> None:
    config = thread("reject")
    waiting = interrupts(app.invoke({"messages": [HumanMessage("800")]}, config))[0]
    gateway.reject(waiting["approvalRequestId"])
    (answer,) = final(app.invoke(Command(resume="decided"), config))
    assert answer["status"] == "rejected" and "declined" in answer["message"]
    assert gateway.executions == []


def test_parallel_calls_are_not_repeated_when_the_node_reruns(gateway: FakeGateway, app: Any) -> None:
    # One model turn, three refunds: 100 (allowed), 750 (needs approval), 120 (allowed). LangGraph runs
    # the three tool calls side by side. The approval interrupts the node while the others are at
    # whatever point they have reached, and on resume the whole node runs again - including refunds
    # that already went through.
    config = thread("parallel")
    waiting = interrupts(app.invoke({"messages": [HumanMessage("100 750 120")]}, config))
    assert len(waiting) == 1 and waiting[0]["parameters"]["amount"] == 750
    before = [parameters["amount"] for _, parameters in gateway.executions]
    assert 750 not in before and len(before) == len(set(before)) and set(before) <= {100, 120}

    gateway.approve(waiting[0]["approvalRequestId"])
    answers = final(app.invoke(Command(resume="decided"), config))

    assert [a["status"] for a in answers] == ["executed", "executed", "executed"]
    assert len({a["targetResourceId"] for a in answers}) == 3
    requests = [c for c in gateway.calls if c.path == "/api/actions/request"]
    assert len(requests) > 3  # the node did run again...
    # ...and every refund happened exactly once, however the first run was cut short.
    assert sorted(parameters["amount"] for _, parameters in gateway.executions) == [100, 120, 750]


def test_threads_do_not_share_keys(gateway: FakeGateway, app: Any) -> None:
    # The scripted model reuses tool-call ids across threads; the thread id keeps the actions apart.
    final(app.invoke({"messages": [HumanMessage("100")]}, thread("customer-a")))
    final(app.invoke({"messages": [HumanMessage("100")]}, thread("customer-b")))
    assert len(gateway.executions) == 2


async def test_async_graph(gateway: FakeGateway) -> None:
    async with gateway.async_client(AGENT) as permit:

        async def no_sleep(seconds: float) -> None:
            return None

        permit._sleep = no_sleep
        app = build(await agoverned_tools(permit, ["Refund.Issue"], on_approval="interrupt"))
        config = thread("async-approval")

        assert (
            final(await app.ainvoke({"messages": [HumanMessage("100")]}, thread("async-allow")))[0]["status"]
            == "executed"
        )
        waiting = interrupts(await app.ainvoke({"messages": [HumanMessage("750")]}, config))[0]
        assert interrupts(await app.ainvoke(Command(resume="check"), config))[0]["type"] == APPROVAL_INTERRUPT
        gateway.approve(waiting["approvalRequestId"])
        assert final(await app.ainvoke(Command(resume="check"), config))[0]["status"] == "executed"
    assert len(gateway.executions) == 2


# ---------------------------------------------------------------- the stock agent builders


class ScriptedChatModel(BaseChatModel):
    """A tool-calling chat model with a script: "refund 750" becomes one Refund_Issue call."""

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        return self

    def _generate(self, messages: list[Any], stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        last = messages[-1]
        if isinstance(last, ToolMessage):
            message = AIMessage(content=str(last.content))
        else:
            call = {
                "name": "Refund_Issue",
                "id": f"call_{len(messages)}",
                "type": "tool_call",
                "args": refund(int(str(last.content).split()[-1])),
            }
            message = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=message)])


def _react_agent(model: Any, tools: list[Any]) -> Any:
    from langgraph.prebuilt import create_react_agent

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # LangGraph 1.x points at langchain.agents.create_agent
        return create_react_agent(model, tools, checkpointer=InMemorySaver())


def _langchain_agent(model: Any, tools: list[Any]) -> Any:
    agents = pytest.importorskip("langchain.agents")
    return agents.create_agent(model, tools=tools, checkpointer=InMemorySaver())


@pytest.mark.parametrize("make_agent", [_react_agent, _langchain_agent], ids=["create_react_agent", "create_agent"])
def test_governed_tools_in_the_stock_agents(gateway: FakeGateway, make_agent: Any) -> None:
    permit = gateway.client(AGENT)
    agent = make_agent(ScriptedChatModel(), governed_tools(permit, ["Refund.Issue"], on_approval="interrupt"))

    def answer(output: dict[str, Any]) -> dict[str, Any]:
        assert "__interrupt__" not in output
        return json.loads(str(output["messages"][-1].content))  # type: ignore[no-any-return]

    assert (
        answer(agent.invoke({"messages": [HumanMessage("refund 100")]}, thread("stock-allow")))["status"] == "executed"
    )
    assert answer(agent.invoke({"messages": [HumanMessage("refund 9000")]}, thread("stock-deny")))["status"] == "denied"

    config = thread("stock-approval")
    (waiting,) = interrupts(agent.invoke({"messages": [HumanMessage("refund 750")]}, config))
    assert waiting["type"] == APPROVAL_INTERRUPT and len(gateway.executions) == 1
    gateway.approve(waiting["approvalRequestId"])
    assert answer(agent.invoke(Command(resume="decided"), config))["status"] == "executed"
    assert [parameters["amount"] for _, parameters in gateway.executions] == [100, 750]
