"""A LangGraph agent whose refunds go through AgentPermit.

    pip install "agentpermit[langgraph]"
    python langgraph_refund_agent.py

What to look at:

* The agent's only tool is a governed one. It holds no credentials for the refund
  system and cannot reach it except through the gateway.
* A refund that needs sign-off *pauses the graph*. The approval happens in AgentPermit
  (here the bundled test double plays the approver). Resuming the graph re-asks the
  gateway and carries on with what was decided.
* The resume value is ignored. Try changing it to "approved": nothing changes, because
  only the gateway's own record of a signed-in approver counts.
* The checkpointer plus the idempotency key (thread id + tool-call id) mean a re-run
  node never refunds twice.

The "model" below is scripted so the example runs with no API key. To use a real one,
replace ``scripted_model`` with a chat model bound to the tools, for example
``init_chat_model("...").bind_tools(tools)``.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from typing_extensions import TypedDict

from agentpermit.integrations.langchain import APPROVAL_INTERRUPT, governed_tools
from agentpermit.testing import FakeGateway

AGENT_ID = "refund-agent"


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


def scripted_model(state: State) -> dict[str, Any]:
    """Stands in for an LLM: asks for the refund, then relays what the tool said."""
    last = state["messages"][-1]
    if isinstance(last, ToolMessage):
        answer = json.loads(str(last.content))
        if answer["status"] == "executed":
            text = f"Done. Your refund reference is {answer['targetResourceId']}."
        elif answer["status"] == "denied":
            text = f"I can't do that: {answer['reason']}"
        else:
            text = f"That did not go through ({answer['status']})."
        return {"messages": [AIMessage(content=text)]}
    amount = int(str(last.content).split()[-1])
    call = {
        "name": "Refund_Issue",
        "id": f"call_{len(state['messages'])}",
        "type": "tool_call",
        "args": {"customerId": "CUST-1", "amount": amount, "currency": "AED", "reason": "Customer request"},
    }
    return {"messages": [AIMessage(content="", tool_calls=[call])]}


def route(state: State) -> str:
    return "tools" if getattr(state["messages"][-1], "tool_calls", None) else END


def build_agent(tools: list[Any]) -> Any:
    graph = StateGraph(State)
    graph.add_node("model", scripted_model)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", route, ["tools", END])
    graph.add_edge("tools", "model")
    return graph.compile(checkpointer=InMemorySaver())  # a checkpointer is what makes pausing possible


def main() -> None:
    gateway = FakeGateway(agents=[AGENT_ID])  # swap for AgentPermitClient(<your gateway URL>, ...)
    permit = gateway.client(AGENT_ID)

    tools = governed_tools(permit, ["Refund.Issue"], on_approval="interrupt")
    agent = build_agent(tools)

    for customer, request in (("alice", "refund 100"), ("bob", "refund 750"), ("carol", "refund 9000")):
        config = {"configurable": {"thread_id": f"chat-{customer}"}}
        print(f"\n{customer}: {request}")
        output = agent.invoke({"messages": [HumanMessage(request)]}, config)

        while "__interrupt__" in output:
            waiting = output["__interrupt__"][0].value
            assert waiting["type"] == APPROVAL_INTERRUPT
            print(f"  [paused] {waiting['actionId']} of {waiting['parameters']['amount']} needs a human approver")
            print(f"           refunds issued so far: {len(gateway.executions)}")

            # ...time passes; someone opens the request in AgentPermit and signs off...
            gateway.approve(waiting["approvalRequestId"], approver="approver@example.com")
            print("  [approver signed off in AgentPermit]")

            output = agent.invoke(Command(resume="check again"), config)

        print("  agent:", output["messages"][-1].content)

    print(f"\nrefunds actually issued: {[p['amount'] for _, p in gateway.executions]}")
    print(f"receipts in the chain:   {[(r['kind'], r['decision']) for r in gateway.receipts]}")
    permit.close()


if __name__ == "__main__":
    main()
