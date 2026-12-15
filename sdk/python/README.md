# agentpermit (Python SDK)

Python client for [AgentPermit](https://github.com/athark20/agentpermit-core), the enforcement and evidence
gateway for AI agents. Before an agent does something real it asks the gateway, which answers **ALLOW**,
**REQUIRE_APPROVAL** or **DENY** and records a signed receipt.

This package is for agents written in Python: a plain loop, LangChain, or LangGraph.

```bash
# not on PyPI yet: install from the repository
pip install "agentpermit[langgraph] @ git+https://github.com/athark20/agentpermit-core#subdirectory=sdk/python"
```

## Ask for an action

```python
from agentpermit import AgentPermitClient, derive_idempotency_key

with AgentPermitClient("http://localhost:8080", agent_id="demo-agent") as permit:
    result = permit.request_action(
        "Refund.Issue",
        {"customerId": "CUST-1", "amount": 100, "currency": "AED", "reason": "Damaged item"},
        idempotency_key=derive_idempotency_key("order-8841", "refund"),
    )

if result.executed:
    print(result.target_resource_id, result.receipt_number)
elif result.pending_approval:
    print("waiting for an approver:", result.action_request_id)
else:
    print(result.describe())  # denied, rejected, failed ... and why
```

Or let it raise unless the action ran:

```python
from agentpermit import ActionDenied, ApprovalPending

try:
    result = permit.execute("Refund.Issue", parameters, idempotency_key=key, wait_timeout=900)
except ActionDenied as denied:
    print(denied.reason_code, denied.reason)  # final: do not retry
except ApprovalPending as waiting:
    save_for_later(waiting.result.action_request_id)
```

## Give a LangGraph agent governed tools

```python
from agentpermit.integrations.langchain import governed_tools

tools = governed_tools(permit, ["Refund.Issue"], on_approval="interrupt")
agent = create_agent(model, tools=tools, checkpointer=checkpointer)
```

A call that needs sign-off pauses the graph. A person approves in AgentPermit; resuming the graph re-asks the
gateway and continues with what was decided. The idempotency key comes from the thread id and the tool-call
id, so a node that runs again never acts twice.

## Test your agent without a gateway

```python
from agentpermit.testing import FakeGateway

gateway = FakeGateway(agents=["refund-agent"])  # a test double: it enforces nothing real
permit = gateway.client("refund-agent")

refund = {"customerId": "CUST-1", "amount": 750, "currency": "AED", "reason": "Late delivery"}
result = permit.request_action("Refund.Issue", refund, idempotency_key="order-1-refund")
assert result.pending_approval  # the seeded policy sends 250 to 2000 for sign-off

gateway.approve(result)  # what an approver does in the console
assert permit.wait_for_outcome(result).executed
```

Run it as a local server with `python -m agentpermit.testing.server --port 8080 --agent demo-agent`.

## Every domain

The gateway starts with 71 actions across 14 domains: banking, finance, identity and access, HR, procurement,
customer service, cloud operations, data, government, healthcare, sales, communications, IT service management
and treasury. The test double starts with the same ones, and `agentpermit.testing.catalog` has what you need
to work in any of them:

```python
from agentpermit.testing import FakeGateway, catalog

print(catalog.domains())  # {'Banking': 11, 'Finance': 11, 'IdentityAccess': 8, ...}

gateway = FakeGateway(agents=["bank-agent"], policy=catalog.sample_policy())
permit = gateway.client("bank-agent")

transfer = catalog.sample_parameters("FundsTransfer.International")
result = permit.request_action("FundsTransfer.International", transfer, idempotency_key="payment-7731-send")
assert result.pending_approval  # CRITICAL: the sample policy asks two different approvers

gateway.approve(result, approver="first.approver@example.com")
gateway.approve(result, approver="second.approver@example.com")
assert permit.wait_for_outcome(result).executed
```

A fresh gateway, real or test double, has rules for refunds only and denies every other action until it has a
rule. `catalog.sample_policy()` is a set of rules for trying things: LOW and MEDIUM actions run, HIGH needs one
approver, CRITICAL needs two. `python examples/catalog_tour.py` runs every domain.

An allowed action then runs against a sandbox, on both: it is receipted, and its result says that no real
system was called (`"sandbox": true`). On a gateway, an administrator connects the real system for each
target; an action whose target has nothing connected comes back `FAILED` with `TARGET_NOT_CONNECTED`.

## What the client guarantees

- **Fail closed.** A network error, an HTTP error or an answer it cannot read is an exception. Only an explicit
  executed outcome is reported as success.
- **Safe retries.** Only calls that produced no decision are retried, always with the identical request and
  idempotency key, so an action cannot run twice.
- **A decision is final.** A denial is never retried. The gateway quarantines an agent that keeps probing.

Full guide, including identity in production, approvals, and the current limits:
[`docs/PRO-CODE.md`](https://github.com/athark20/agentpermit-core/blob/main/docs/PRO-CODE.md).

## Develop

```bash
pip install -e ".[dev]"
pytest                      # unit tests, plus the contract tests against the test double
ruff check . && ruff format --check . && mypy
```

The contract tests in `tests/contract` run unchanged against a real gateway:

```bash
AGENTPERMIT_TEST_GATEWAY_URL=http://127.0.0.1:8080 pytest tests/contract
```

Use a throwaway standalone gateway for that (see `tests/contract/conftest.py`): the tests register agents,
issue simulated refunds and deliberately get one agent quarantined. One test also replaces the gateway's
rules and puts them back; it is skipped unless `AGENTPERMIT_TEST_ALLOW_POLICY_PUBLISH=1` is set.

The test double's action catalogue is a copy of the repository's `config/` folder. After changing a file there,
run `python scripts/sync_catalog.py`; a test fails if you forget.

Apache-2.0. "AgentPermit" is a trademark of AgentPermit.
