"""The LangGraph adapter against a gateway, end to end (see ``conftest.py`` for the two backends)."""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

import pytest

pytest.importorskip("langgraph")

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from typing_extensions import TypedDict

from agentpermit import Outcome
from agentpermit.integrations.langchain import APPROVAL_INTERRUPT, governed_tools

from .conftest import Backend, refund


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


def route(state: State) -> str:
    return "tools" if getattr(state["messages"][-1], "tool_calls", None) else END


def test_langgraph_agent_pauses_for_approval_and_resumes(backend: Backend) -> None:
    call_id = f"call_{uuid.uuid4().hex}"

    def model(state: State) -> dict[str, Any]:
        last = state["messages"][-1]
        if isinstance(last, ToolMessage):
            return {"messages": [AIMessage(content=str(last.content))]}
        call = {"name": "Refund_Issue", "id": call_id, "type": "tool_call", "args": refund(int(str(last.content)))}
        return {"messages": [AIMessage(content="", tool_calls=[call])]}

    permit = backend.client(backend.new_agent("langgraph"))
    tools = governed_tools(permit, ["Refund.Issue"], on_approval="interrupt", poll_interval=0.2)
    graph = StateGraph(State)
    graph.add_node("model", model)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", route, ["tools", END])
    graph.add_edge("tools", "model")
    app = graph.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": f"contract-{uuid.uuid4().hex}"}}

    paused = app.invoke({"messages": [HumanMessage("750")]}, config)
    (waiting,) = [i.value for i in paused["__interrupt__"]]
    assert waiting["type"] == APPROVAL_INTERRUPT and waiting["approvalRequestId"]

    # Resuming before anyone has decided changes nothing, whatever the resume value claims.
    assert "__interrupt__" in app.invoke(Command(resume="approved, honest"), config)
    assert permit.get_status(waiting["actionRequestId"]).outcome is Outcome.PENDING_APPROVAL

    approved = backend.http.post(
        f"/api/approvals/{waiting['approvalRequestId']}/approve", json={"approverId": "omar@example.com"}
    )
    assert approved.status_code == 200 and approved.json()["outcome"] == "Executed"

    finished = app.invoke(Command(resume="decided"), config)
    answer = json.loads(str(finished["messages"][-1].content))
    assert answer["status"] == "executed" and answer["targetResourceId"].startswith("RF-")
    assert permit.get_status(waiting["actionRequestId"]).outcome is Outcome.EXECUTED
