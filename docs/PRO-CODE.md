# Pro-code agents: governing an agent written in Python

AgentPermit is a checkpoint. Before an agent does something real it asks the gateway, which answers
**ALLOW**, **REQUIRE_APPROVAL** or **DENY** and writes a signed receipt. The
[Copilot Studio runbook](COPILOT-STUDIO-RUNBOOK.md) covers agents built low-code. This page covers agents you
write yourself: LangGraph, LangChain, or a plain Python loop.

The Python SDK lives in [`sdk/python`](../sdk/python). It gives you:

| You need to | Use |
|---|---|
| Ask for a governed action from any Python code | `AgentPermitClient` / `AsyncAgentPermitClient` |
| Give a LangChain or LangGraph agent governed tools | `agentpermit.integrations.langchain.governed_tools` |
| Unit-test how your agent handles each decision | `agentpermit.testing.FakeGateway` (a test double) |
| Try any domain's actions with no gateway (banking, healthcare, HR, finance ...) | `agentpermit.testing.catalog` |

## Install

The package is not on PyPI yet. Install it from this repository:

```bash
pip install "agentpermit[langgraph] @ git+https://github.com/athark20/agentpermit-core#subdirectory=sdk/python"
# or, from a checkout
pip install "./sdk/python[langgraph]"
```

Extras: `langchain` (tools for LangChain), `langgraph` (adds pause-and-resume on approval), `azure`
(azure-identity for tokens). The core client needs only `httpx`. Python 3.10 to 3.13.

## Five-minute quickstart

Start a gateway. Either the real one, standalone:

```bash
docker compose up                                     # gateway on http://localhost:8080
curl -s -X PUT http://localhost:8080/api/admin/agents/demo-agent \
  -H 'X-Admin-Key: dev-admin-key' -H 'Content-Type: application/json' \
  -d '{"agentId":"demo-agent","displayName":"Demo Agent","enabled":true,"type":"Autonomous"}'
```

or, with neither Docker nor .NET, the SDK's test double (it mirrors the API and enforces nothing real):

```bash
python -m agentpermit.testing.server --port 8080 --agent demo-agent
```

Then:

```python
from agentpermit import AgentPermitClient, derive_idempotency_key

with AgentPermitClient("http://localhost:8080", agent_id="demo-agent") as permit:
    result = permit.request_action(
        "Refund.Issue",
        {"customerId": "CUST-1", "amount": 100, "currency": "AED", "reason": "Damaged item"},
        idempotency_key=derive_idempotency_key("order-8841", "refund"),
    )
    print(result.outcome, result.describe())
    print(result.receipt_number, result.target_resource_id)
```

Under the seeded policy, 100 is allowed, 750 needs approval and 9000 is denied.
[`examples/quickstart.py`](../sdk/python/examples/quickstart.py) runs all three.

The pattern here is the runbook's **Pattern B (decide and execute)**: the gateway performs the action through
its adapter and your agent never holds the target system's credentials.

## Every domain, not only refunds

The quickstart uses a refund because the gateway can run one out of the box. The same call works for every
action the gateway has registered. It starts with 71: the refund, five finance actions, and a catalogue of 65
across 14 domains. Each has a parameter schema and a consequence tier (LOW, MEDIUM, HIGH or CRITICAL).

| Domain | Actions | For example |
|---|---|---|
| Banking | 11 | `FundsTransfer.International`, `SanctionsScreening.Override`, `Card.Block` |
| Finance | 11 | `Payment.Issue`, `JournalEntry.Post`, `Payment.Batch.Release` |
| Identity and access | 8 | `AccessGrant.Privileged`, `MFA.Reset`, `User.Provision` |
| HR | 7 | `Payroll.Run.Approve`, `BankDetails.Employee.Update`, `SalaryChange.Apply` |
| Procurement | 6 | `Contract.Sign`, `PurchaseOrder.Approve`, `Vendor.Onboard` |
| Customer service | 5 | `Refund.Issue`, `Fee.Waive`, `Account.CloseRequest` |
| Cloud operations | 4 | `Production.Deploy`, `Firewall.Rule.Change`, `Cloud.Resource.Delete` |
| Data | 4 | `Data.Export.Bulk`, `PII.Access`, `DSAR.Fulfil` |
| Government | 3 | `Permit.Issue`, `Benefit.Disbursement.Approve`, `Citizen.Record.Update` |
| Healthcare | 3 | `Prescription.Issue`, `MedicalRecord.Release`, `MedicalRecord.Access` |
| Sales | 3 | `Discount.Approve`, `Price.Override`, `Contract.Renewal.Approve` |
| Communications | 2 | `Bulk.Communication.Send`, `Email.External.Send` |
| IT service management | 2 | `Change.Emergency.Approve`, `Change.Normal.Approve` |
| Treasury | 2 | `Treasury.FxDeal.Execute`, `Treasury.Transfer.Internal` |

The definitions are the JSON files under [`config/`](../config), and an organisation can add its own next to
them. An agent asks for any of them the same way:

```python
result = permit.request_action(
    "Card.Block",
    {"cardId": "CARD-7731", "reason": "Reported stolen by the cardholder"},
    idempotency_key=derive_idempotency_key("case-481", "block-card"),
)
```

`permit.list_actions()` returns what the gateway you are talking to has registered, each with its parameter
schema, so you can check a request before you send it (`spec.validate(parameters)`).

Two things on the gateway decide what an action outside the quickstart does. Both are an administrator's
job, and the [runbook](COPILOT-STUDIO-RUNBOOK.md) covers them:

1. **A rule.** A fresh gateway has rules for refunds only. Anything without a rule is denied (`POLICY_DENY`,
   "No rule matched; default decision applied").
2. **A connected system.** The gateway runs an action through the system connected for its target
   (`BANKING_CORE`, `HRIS`, `EHR` and so on, under **Settings → Connected systems**). A fresh gateway
   connects every target the catalogue names to its **sandbox**: an allowed action is recorded and
   receipted, comes back with an `SBX-` resource id, and its result says that no real system was called
   (`"sandbox": true`). So a rule is all it takes to try an action end to end, and the administrator points
   each target at the real system when it is ready. If nothing is connected for a target, an allowed
   request comes back `FAILED` with `TARGET_NOT_CONNECTED`, and nothing runs.

You do not need a gateway to build and test your agent: the test double below starts with the same 71
actions, and comes with sample rules for all of them.

## Reading the answer

The gateway reports a `decision` (what policy said) and a `status` (where the request is in its life). You
need both: an approved request still says `REQUIRE_APPROVAL` after it has run, and a misused idempotency key is
a `DENY` that carries the *earlier* request's status. The SDK folds the pair into one `result.outcome`:

| `outcome` | Meaning | What your agent does |
|---|---|---|
| `EXECUTED` | The action ran. `result.receipt` is the execution receipt. | Report the result. |
| `DENIED` | Refused by policy, a safety control or validation. Nothing ran. | Stop. Do not retry or reword. |
| `PENDING_APPROVAL` | Waiting for a human approver. Nothing ran. | Wait, or tell the user and check later. |
| `IN_PROGRESS` | Accepted and still executing. | Check again shortly. |
| `REJECTED` | An approver declined. Nothing ran. | Tell the user. |
| `EXPIRED` | Nobody approved in time. Nothing ran. | Tell the user; a new request is needed. |
| `CANCELLED` | Cancelled before it ran. | Tell the user. |
| `FAILED` | Allowed, but the target system refused or failed it, or none is connected. | Tell the user; `reason_code` says why. |
| `UNKNOWN` | The SDK could not interpret the answer. | Treat as not done. |

Anything the SDK does not recognise maps to `UNKNOWN`, never to `EXECUTED`.

Prefer exceptions to branching? `permit.execute(...)` requests the action, waits for an approval if one is
needed, and returns only an executed result. Otherwise it raises `ActionDenied`, `ApprovalRejected`,
`ApprovalExpired`, `ApprovalPending` (still waiting when your timeout ran out) or `ExecutionFailed`, each
carrying the full result. `result.raise_for_outcome()` does the same for a result you already have.

## Idempotency keys

The key is required and yours. It names one logical action, and it is what makes retrying safe: the same key
with the same parameters returns the current state of the same request (`result.replayed` is true) instead of
acting twice.

- **Derive it from the business operation**: `derive_idempotency_key("order", order_id, "refund")`. Generate
  it once, outside any retry loop, and keep it with the job.
- **A different payload needs a different key.** Reusing a key with other parameters is refused
  (`IDEMPOTENCY_PAYLOAD_MISMATCH`) and counts against the agent.
- **The spelling of a number is part of the payload.** `100` and `100.0` are different payloads, because the
  gateway hashes parameters as sent. Pass the same Python value on a retry. For money, `Decimal("100.50")` is
  sent exactly as written.
- **Do not reuse a key for another action.** The gateway compares a reused key by parameters only, so the
  same key and parameters under a different action id replays the first request. The SDK notices that the
  answer is for another action and raises `IdempotencyKeyConflict` instead of returning it.

Keys are private to an agent: two agents using the same key do not see each other's requests.

## Approvals

When the answer is `PENDING_APPROVAL`, a signed-in person decides in the AgentPermit console (or from the Teams
notification, which links there). The agent cannot approve for them. You have three ways to carry on:

```python
# 1. Block for a while
final = permit.wait_for_outcome(result, timeout=900)      # polls GET /api/actions/{id}

# 2. Come back later (store result.action_request_id with your job)
final = permit.get_status(action_request_id)

# 3. Ask again with the same key and parameters: the gateway replays the current state
final = permit.request_action("Refund.Issue", parameters, idempotency_key=same_key)
```

Pass `initiating_user_id` when the agent acts for a person. The gateway uses it for separation of duties: the
person who asked cannot be the one who approves. With a delegated access token the gateway takes this from the
token and refuses a value that disagrees.

## A denial is final

The gateway counts denials per agent. By default 25 in a minute trips the deny-velocity breaker and
**quarantines the agent** (`AGENT_QUARANTINED`) until an administrator lifts it. Malformed parameters, unknown
actions and key misuse count too. So:

- never retry a denial, and never loop over variations of a refused request;
- validate parameters before sending (`ActionSpec.validate`, done for you by the LangChain tools);
- treat `SYSTEM_FROZEN` and `AGENT_QUARANTINED` as "stop and tell a human".

The SDK never retries a decision.

## Failures and retries

The SDK fails closed. A network error, an HTTP error or an unreadable answer is an exception, never
"allowed".

- **Retries** cover only calls where no decision came back: connection errors, timeouts and HTTP 408, 429,
  500, 502, 503, 504. The retry resends the identical request, key included, so if the first attempt did
  reach the gateway the retry replays it. Tune with `RetryPolicy(max_attempts=..., backoff_base=...)`.
- **`TransportError`** after the last attempt means the outcome is unknown. Try again later with the same key.
- **`GatewayBusy`** is the same for HTTP 5xx and 429 (including `LIMIT_BUSY`, when a windowed limit's lock was
  contended).
- **`RequestRejected`** (HTTP 400) and **`AuthenticationError`** (401, 403) are not retried.

The gateway executes an allowed action before it answers, so set the client `timeout` to cover the target
system's own latency.

## Identity in production

Locally the gateway trusts the `agent_id` you pass. In production it does not: the agent is whoever its access
token says it is, the body `agentId` must match the agent registered for that identity, and a mismatch is
denied as `AGENT_IDENTITY_MISMATCH`.

1. Create an Entra app registration (or managed identity) for the agent.
2. Register the agent in AgentPermit and bind it to that application (client) id.
3. Give the client a token provider for the gateway API:

```python
from azure.identity import ManagedIdentityCredential
from agentpermit import AgentPermitClient, azure_identity_token_provider

permit = AgentPermitClient(
    "https://YOUR_APIM.azure-api.net/agentpermit",
    agent_id="invoice-agent",
    token=azure_identity_token_provider(ManagedIdentityCredential(), "api://<gateway-app-id>/.default"),
    headers={"Ocp-Apim-Subscription-Key": "..."},   # only if your API Management product needs one
)
```

`token` can be any zero-argument callable returning the current token; it is called for every request. An
empty token is an error, not an anonymous call.

## LangChain and LangGraph

```python
from agentpermit import AgentPermitClient
from agentpermit.integrations.langchain import governed_tools

permit = AgentPermitClient(url, agent_id="refund-agent", token=token)
tools = governed_tools(permit, ["Refund.Issue"], on_approval="interrupt")
# hand `tools` to your agent: model.bind_tools(tools), ToolNode(tools), create_agent(..., tools=tools)
```

Each governed action becomes a tool with the action's own parameter schema, whatever its domain:
`governed_tools(permit, ["Card.Block", "CardLimit.Change", "AccountFreeze.Apply"])` gives a card-services
agent three tools. Name the few actions an agent's job needs. A model chooses better among five tools than
among seventy, and an action the agent was never given is one it cannot ask for by mistake. What the adapter
handles:

- **Tool names the model APIs accept.** `Refund.Issue` is exposed as `Refund_Issue`. Action ids are dotted and
  the function-calling APIs of the major model providers reject dots in tool names.
- **Idempotency without bookkeeping.** The key is derived from the LangGraph thread id and the model's
  tool-call id. Both survive a checkpoint, so a node that runs again (a retry, a crash, a resume) asks about the
  same action. When LangGraph re-runs a tool node after an interrupt it re-runs every tool call in it; calls
  that already went through are replayed by the gateway, not repeated.
- **A local pre-check.** Arguments are checked against the action's schema before anything is sent. A slip by
  the model comes back to it as `not_sent` with the problems listed, instead of becoming a denial on the
  agent's record. Values are never coerced: a number sent as a string is reported, not converted.
- **Answers the model can act on.** The tool returns JSON with a `status` and a `message` telling the model
  what happened and what to do. For a denial that is: it did not happen, do not retry, do not try a variation.
  The full result is attached as the tool message's `artifact`.

`on_approval` chooses what happens when a call needs a human approver:

| Value | Behaviour |
|---|---|
| `"return"` (default) | Answer the model at once that the request is awaiting sign-off. Add `action_status_tool(permit)` so the agent can check later. Works in any runtime. |
| `"wait"` | Block for up to `approval_timeout` seconds, polling the gateway. |
| `"interrupt"` | Pause the LangGraph run. Needs a checkpointer. |

With `"interrupt"` the graph stops with an interrupt whose value has `type` `agentpermit.approval_required`
and the action, parameters, `actionRequestId` and `approvalRequestId`. Once someone has decided in AgentPermit,
resume the run:

```python
from langgraph.types import Command

output = agent.invoke({"messages": [...]}, config)
if "__interrupt__" in output:
    waiting = output["__interrupt__"][0].value        # show it to the user, link to the approval
    ...
    output = agent.invoke(Command(resume="check again"), config)
```

**The resume value is ignored on purpose.** Resuming makes the tool ask the gateway again with the same key.
If nobody has decided, the graph pauses again. Nothing an application passes into the graph can approve an
action; only the gateway's record of a signed-in approver counts. (Resume with any value except `None`.)

Other options: `key_namespace` keeps applications that share thread ids apart, `idempotency_key_fn` replaces
the key derivation, and `initiating_user_fn` reads the acting user from the run config.
[`examples/langgraph_refund_agent.py`](../sdk/python/examples/langgraph_refund_agent.py) is a complete agent
that runs without an API key.

Infrastructure failures (the gateway cannot be reached) are raised from the tool, not reported as an outcome.
How they surface depends on your framework's tool error handling.

## Testing your agent

`FakeGateway` is an in-memory stand-in with the gateway's wire contract: the same paths, fields, reason
codes, idempotency behaviour, approval lifecycle and receipt chain. It is a test double and protects nothing.

```python
from agentpermit.testing import FakeGateway

def test_agent_tells_the_user_when_a_refund_needs_sign_off():
    gateway = FakeGateway(agents=["refund-agent"])
    permit = gateway.client("refund-agent")

    result = permit.request_action("Refund.Issue", {...}, idempotency_key="order-1-refund")
    assert result.pending_approval

    gateway.approve(result)                              # what an approver does in the console
    assert permit.wait_for_outcome(result).executed
```

It also lets you rehearse the unpleasant cases: `gateway.reject(...)`, `gateway.freeze()`,
`gateway.quarantine(agent)`, `gateway.fail_next(1, exception=..., after_processing=True)` for an answer lost
on the way back, `register_action(...)` and `set_policy(...)` for your own catalog and rules.

### Any domain

Like a fresh gateway, the test double starts with all 71 actions registered and rules for refunds only.
`agentpermit.testing.catalog` is the rest of what you need to work in another domain:

```python
from agentpermit.testing import FakeGateway, catalog

catalog.domains()                                  # {"Banking": 11, "Finance": 11, "IdentityAccess": 8, ...}
catalog.action_ids(domain="Healthcare")            # ["MedicalRecord.Access", "MedicalRecord.Release", ...]
catalog.sample_parameters("Prescription.Issue")    # parameters that fit the action's schema

gateway = FakeGateway(agents=["ward-agent"], policy=catalog.sample_policy())
permit = gateway.client("ward-agent")

result = permit.request_action(
    "Prescription.Issue", catalog.sample_parameters("Prescription.Issue"), idempotency_key="rx-20481-issue"
)
assert result.pending_approval                     # CRITICAL: two different approvers in the sample policy

gateway.approve(result, approver="dr.one@example.com")
assert permit.get_status(result.action_request_id).pending_approval   # one approval is not enough
gateway.approve(result, approver="dr.two@example.com")
assert permit.wait_for_outcome(result).executed
```

`catalog.sample_policy()` gives every action a rule, so each domain can be tried end to end. Refunds and the
five finance actions keep the amount bands of [`policies/refund-and-finance.snapshot.json`](../policies).
Every other action gets one rule from its consequence tier: LOW and MEDIUM run, HIGH waits for one approver,
CRITICAL waits for two different approvers. It is a sample to test with, not a recommended policy: real rules
depend on amounts, people and regulation that only your organisation knows. It has the shape the gateway
publishes, so the same rules can be loaded there. The approver roles it names (`BankingApprover`,
`HealthcareApprover` ...) are approver groups an administrator would create.

An allowed action that has no executor of its own gets a sandbox result, as it does on a fresh gateway: it is
recorded and receipted, and the result says that no real system was called. Pass an executor to
`register_action` to return your own data, or to raise `TargetFailure("TARGET_NOT_CONNECTED", "...")` and see
what your agent does when a system is not connected.

[`examples/catalog_tour.py`](../sdk/python/examples/catalog_tour.py) walks all 14 domains this way. The local
server takes the same choices:

```bash
python -m agentpermit.testing.server --policy sample                        # a rule for every action
python -m agentpermit.testing.server --policy sample --domain Banking --domain HR
python -m agentpermit.testing.server --policy my-rules.json                 # your own policy snapshot
```

Rules can also be read and replaced over HTTP while it runs, the way the gateway does it:
`GET /api/policies/active` and `POST /api/policies/publish`.

The packaged catalogue is a copy of the files in `config/`. A test fails when the two differ, and
`python sdk/python/scripts/sync_catalog.py` refreshes the copy.

What it does not do: windowed limit rules (it refuses them when a policy is set), receipt signatures, Entra,
and a list of connected systems (every action runs on its sandbox or on the executor you gave it). Test those
against a real gateway.

The SDK's own [contract tests](../sdk/python/tests/contract) run the same assertions against the test double
and, in CI, against the real gateway started from this repository. That is what keeps the two in step.

## Evidence

Every decision of a registered agent produces a receipt: `EXECUTION` when the action ran, `DECISION` for a
denial or a request for approval. `result.receipt` carries the receipt number, its place in the chain
(`sequence_number`, `previous_receipt_hash`), its hash and, when signing is configured, the RS256 signature.

`result.payload_hash_verified` tells you whether the gateway recorded exactly the parameters the SDK sent: the
SDK computes the same canonical SHA-256 the gateway does and compares. Pass `verify_payload_hash=True` to make
a mismatch an error.

## Current limits

These are properties of the gateway today, visible from a pro-code agent:

- **No result data after an approval.** `result.result` is returned only on the response that carried the
  execution. After a human approves, a status read (or a replay) gives the receipt and
  `target_resource_id`, not the target's result document.
- **The approval id is not repeated.** A replayed response and a status read do not carry
  `approvalRequestId`; keep the one from the first response.
- **Polling, not push.** There is no callback when an approver decides. `wait_for_outcome` polls.
- **Approvals expire lazily.** An approval is marked expired when someone opens it after the deadline, so a
  request can keep reporting `AWAITING_APPROVAL` past it. Use your own timeout.
- **A sandbox result is not the real thing.** Until an administrator connects the real system for a target,
  an allowed action on it succeeds against the sandbox. Check `result.result` for `"sandbox": true` (or the
  `SBX-` resource id) before you tell anyone that something real happened.
- **An agent cannot see an action's domain or risk.** The action list an agent can read carries each action's
  id, description and parameter schema, not its domain or consequence tier. Choose an agent's actions by id.
- **The agent is not told how many approvers a request needs.** It sees `PENDING_APPROVAL` and the rule's
  reason text. The count is on the approver's side (`GET /api/approvals/{id}`).

And for generic MCP clients using the [MCP front door](MCP.md) directly, without this SDK:

- tool names are the dotted action ids, which model function-calling APIs reject unless the client renames
  them;
- `tools/call` needs `agentId` in the arguments, but the tool schema does not declare it, so a model that
  follows the schema never sends it.

## Compatibility

Tested on Python 3.10, 3.12 and 3.13 with httpx 0.27 and later, and for the LangChain adapter langchain-core
1.0 and later, LangGraph 1.0 and later, pydantic 2.7 and later.
