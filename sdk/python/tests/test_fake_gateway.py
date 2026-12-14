"""The test double itself: it has to behave like the gateway to be worth testing against."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentpermit import AgentPermitClient, Outcome
from agentpermit.testing import BASELINE_POLICY, REFUND_ACTION, Execution, FakeGateway, catalog
from agentpermit.testing.server import main, serve

from conftest import AGENT, refund

REPO_ROOT = Path(__file__).resolve().parents[3]


def post(gateway: FakeGateway, path: str, body: Any) -> tuple[int, Any]:
    status, _, payload = gateway.handle("POST", path, {"Content-Type": "application/json"}, json.dumps(body).encode())
    return status, json.loads(payload) if payload else None


def rpc(gateway: FakeGateway, method: str, params: Any = None, request_id: Any = 1) -> Any:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return post(gateway, "/mcp", message)


# ---------------------------------------------------------------- kept in step with the repo


@pytest.mark.skipif(not (REPO_ROOT / "policies").is_dir(), reason="runs inside the agentpermit-core repository")
def test_embedded_policy_and_action_match_the_gateways_seed_files() -> None:
    assert json.loads((REPO_ROOT / "policies" / "refund-baseline.snapshot.json").read_text()) == BASELINE_POLICY
    assert json.loads((REPO_ROOT / "config" / "first-action.json").read_text()) == REFUND_ACTION


# ---------------------------------------------------------------- the envelope


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"agentId": AGENT, "idempotencyKey": "key-12345", "parameters": {}}, "actionId is required."),
        ({"actionId": "Refund.Issue", "idempotencyKey": "key-12345", "parameters": {}}, "agentId is required."),
        ({"actionId": "Refund.Issue", "agentId": AGENT, "parameters": {}}, "idempotencyKey is required"),
        ({"actionId": "Refund.Issue", "agentId": AGENT, "idempotencyKey": "short", "parameters": {}}, "at least 8"),
        (
            {"actionId": "Refund.Issue", "agentId": AGENT, "idempotencyKey": "key-12345", "parameters": []},
            "JSON object",
        ),
        (
            {
                "actionId": "Refund.Issue",
                "agentId": AGENT,
                "idempotencyKey": "key-12345",
                "parameters": {},
                "correlationId": "nope",
            },
            "correlationId must be a valid UUID",
        ),
    ],
)
def test_malformed_envelopes_are_400_and_leave_no_trace(gateway: FakeGateway, body: Any, detail: str) -> None:
    status, problem = post(gateway, "/api/actions/request", body)
    assert status == 400 and problem["code"] == "VALIDATION" and problem["title"] == "Invalid action request"
    assert detail in problem["detail"] and problem["traceId"]
    assert gateway.receipts == []


def test_unparsable_json_is_400(gateway: FakeGateway) -> None:
    status, _, payload = gateway.handle("POST", "/api/actions/request", {}, b"{not json")
    assert status == 400 and json.loads(payload)["code"] == "BAD_REQUEST"


def test_response_has_every_contract_field(gateway: FakeGateway) -> None:
    _, body = post(
        gateway,
        "/api/actions/request",
        {"actionId": "Refund.Issue", "agentId": AGENT, "idempotencyKey": "key-12345", "parameters": refund()},
    )
    assert set(body) == {
        "correlationId",
        "actionRequestId",
        "actionId",
        "agentId",
        "decision",
        "status",
        "enforcementMode",
        "computedDecision",
        "policyCode",
        "policyVersion",
        "reasonCode",
        "reason",
        "payloadHash",
        "approvalRequestId",
        "receipt",
        "result",
        "receiptNumber",
        "targetResourceId",
        "replayed",
        "evaluatedAtUtc",
    }
    assert set(body["receipt"]) == {
        "receiptId",
        "receiptNumber",
        "kind",
        "sequenceNumber",
        "executionStatus",
        "targetResourceId",
        "payloadHash",
        "receiptHash",
        "previousReceiptHash",
        "signature",
        "signatureAlgorithm",
        "signingKeyId",
        "createdAtUtc",
    }
    assert isinstance(body["result"], str) and json.loads(body["result"])["status"] == "Settled"
    assert body["receiptNumber"].startswith("RCPT-") and len(body["receiptNumber"]) == 21
    assert body["policyCode"] == "Refund.Issue.AmountThreshold" and body["policyVersion"] == "2.0.0"
    assert body["evaluatedAtUtc"].endswith("+00:00") and len(body["evaluatedAtUtc"].split(".")[1]) == 13


def test_payload_hash_uses_the_text_the_number_arrived_as(gateway: FakeGateway) -> None:
    def send(raw_amount: str, key: str) -> str:
        # Built by hand so the number reaches the gateway in exactly this spelling.
        raw = (
            '{"actionId":"Refund.Issue","agentId":"' + AGENT + '","idempotencyKey":"' + key + '","parameters":'
            '{"reason":"Damaged item","customerId":"CUST-1","currency":"AED","amount":' + raw_amount + "}}"
        )
        _, _, payload = gateway.handle("POST", "/api/actions/request", {}, raw.encode())
        return str(json.loads(payload)["payloadHash"])

    from agentpermit import payload_hash

    assert send("100", "hash-key-001") == payload_hash(refund(100))
    assert send("100.0", "hash-key-002") == payload_hash(refund(100.0))
    assert send("1e2", "hash-key-003") not in (payload_hash(refund(100)), payload_hash(refund(100.0)))


# ---------------------------------------------------------------- policy and schema


@pytest.mark.parametrize(
    ("amount", "decision"),
    [(0.01, "ALLOW"), (249.99, "ALLOW"), (250, "REQUIRE_APPROVAL"), (2000, "REQUIRE_APPROVAL"), (2000.01, "DENY")],
)
def test_baseline_policy_bands(gateway: FakeGateway, amount: float, decision: str) -> None:
    with gateway.client(AGENT) as permit:
        assert (
            permit.request_action("Refund.Issue", refund(amount), idempotency_key=f"band-{amount}-key").decision.value
            == decision
        )


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"amount": 0}, "greater than 0"),
        ({"amount": 1000001}, "above maximum"),
        ({"amount": "100"}, "expected type 'number'"),
        ({"currency": "USD"}, "const"),
        ({"reason": "x"}, "shorter than minLength"),
        ({"customerId": ""}, "shorter than minLength"),
        ({"note": "extra"}, "additional property 'note'"),
    ],
)
def test_schema_violations_are_denied_as_invalid_parameters(
    gateway: FakeGateway, overrides: Any, fragment: str
) -> None:
    with gateway.client(AGENT) as permit:
        result = permit.request_action("Refund.Issue", refund(**overrides), idempotency_key="schema-key-001")
    assert result.reason_code == "INVALID_PARAMETERS" and fragment in (result.reason or "")


def test_missing_required_parameter(gateway: FakeGateway) -> None:
    parameters = refund()
    del parameters["reason"]
    with gateway.client(AGENT) as permit:
        result = permit.request_action("Refund.Issue", parameters, idempotency_key="schema-key-002")
    assert "missing required property 'reason'" in (result.reason or "")


def test_custom_policy_operators(gateway: FakeGateway) -> None:
    gateway.register_action(
        {
            "actionId": "Access.Grant",
            "displayName": "Grant access",
            "risk": "Privileged",
            "requestSchema": {"type": "object"},
        }
    )
    gateway.set_policy(
        {
            "policyCode": "Access",
            "version": "7",
            "defaultDecision": "DENY",
            "rules": [
                {
                    "id": "r1",
                    "priority": 1,
                    "actionId": "Access.Grant",
                    "decision": "DENY",
                    "reason": "No production admin.",
                    "conditions": [
                        {"field": "role", "operator": "in", "value": ["admin", "owner"]},
                        {"field": "environment", "operator": "equals", "value": "PROD"},
                    ],
                },
                {
                    "id": "r2",
                    "priority": 2,
                    "decision": "REQUIRE_APPROVAL",
                    "requiredApprovals": 2,
                    "conditions": [
                        {"field": "action.risk", "operator": "equals", "value": "privileged"},
                        {"field": "ticket", "operator": "exists", "value": True},
                    ],
                },
                {
                    "id": "r3",
                    "priority": 3,
                    "actionId": "Access.Grant",
                    "decision": "ALLOW",
                    "conditions": [
                        {"field": "role", "operator": "notIn", "value": ["admin", "owner"]},
                        {"field": "days", "operator": "lessThanOrEqual", "value": "7"},
                    ],
                },
            ],
        }
    )
    with gateway.client(AGENT) as permit:

        def ask(key: str, **parameters: Any) -> Any:
            return permit.request_action("Access.Grant", parameters, idempotency_key=key)

        assert ask("access-key-01", role="Admin", environment="prod").reason == "No production admin."
        two_person = ask("access-key-02", role="admin", environment="DEV", ticket="T-9")
        assert two_person.pending_approval and gateway.pending_approvals()[0]["requiredApprovals"] == 2
        assert ask("access-key-03", role="reader", days=7).executed
        assert ask("access-key-04", role="reader", days=8).reason == "No rule matched; default decision applied."
        assert ask("access-key-04b", role="reader").denied  # a missing field never satisfies an ordering operator
        assert ask("access-key-05", role="reader", days=3).policy_version == "7"


def test_aggregate_rules_are_refused_not_ignored(gateway: FakeGateway) -> None:
    with pytest.raises(ValueError, match="aggregate"):
        gateway.set_policy(
            {
                "rules": [
                    {
                        "decision": "DENY",
                        "conditions": [
                            {
                                "field": "amount",
                                "operator": "greaterThan",
                                "value": 5000,
                                "aggregate": {"function": "sum", "window": "PT24H"},
                            }
                        ],
                    }
                ]
            }
        )


# ---------------------------------------------------------------- approvals


def test_two_person_approval(gateway: FakeGateway) -> None:
    policy = json.loads(json.dumps(BASELINE_POLICY))
    policy["rules"][1]["requiredApprovals"] = 2
    gateway.set_policy(policy)
    with gateway.client(AGENT) as permit:
        pending = permit.request_action("Refund.Issue", refund(750), idempotency_key="quorum-key-01")
        first = gateway.approve(pending, approver="omar@example.com")
        assert (first["httpStatus"], first["outcome"], first["approvalsReceived"]) == (202, "ApprovalRecorded", 1)
        assert permit.get_status(pending.action_request_id or "").pending_approval
        assert gateway.approve(pending, approver="Omar <omar@example.com>")["outcome"] == "AlreadyApprovedByYou"
        assert gateway.pending_approvals()[0]["approvedBy"] == ["omar@example.com"]
        final = gateway.approve(pending, approver="lena@example.com")
        assert final["outcome"] == "Executed" and final["receipt"]["kind"] == "EXECUTION"
        assert permit.get_status(pending.action_request_id or "").executed
    assert len(gateway.executions) == 1


def test_approval_endpoints_over_http(gateway: FakeGateway) -> None:
    with gateway.client(AGENT) as permit:
        pending = permit.request_action("Refund.Issue", refund(750), idempotency_key="approval-http-01")
    http = httpx.Client(transport=gateway.transport(), base_url=gateway.base_url)
    listed = http.get("/api/approvals/pending").json()
    assert [a["approvalRequestId"] for a in listed] == [pending.approval_request_id]
    summary = http.get(f"/api/approvals/{pending.approval_request_id}").json()
    assert (
        summary["parameters"] == refund(750)
        and summary["amount"] == 750
        and summary["approverRole"] == "RefundApprover"
    )
    assert summary["payloadHash"] == pending.payload_hash

    tampered = http.post(
        f"/api/approvals/{pending.approval_request_id}/approve", json={"expectedPayloadHash": "A" * 64}
    )
    assert tampered.status_code == 409 and tampered.json()["outcome"] == "PayloadChanged"
    approved = http.post(
        f"/api/approvals/{pending.approval_request_id}/approve", json={"approverId": "omar@example.com"}
    )
    assert approved.status_code == 200 and approved.json()["outcome"] == "Executed"
    again = http.post(f"/api/approvals/{pending.approval_request_id}/approve", json={})
    assert again.status_code == 409 and again.json()["outcome"] == "AlreadyDecided"
    assert http.post("/api/approvals/00000000-0000-0000-0000-000000000001/reject", json={}).status_code == 404
    assert http.get("/api/approvals/00000000-0000-0000-0000-000000000001").status_code == 404


def test_approve_accepts_ids_and_results(gateway: FakeGateway) -> None:
    with gateway.client(AGENT) as permit:
        a = permit.request_action("Refund.Issue", refund(750), idempotency_key="approve-by-01")
        b = permit.request_action("Refund.Issue", refund(751), idempotency_key="approve-by-02")
        c = permit.request_action("Refund.Issue", refund(752), idempotency_key="approve-by-03")
        assert gateway.approve(a.approval_request_id)["outcome"] == "Executed"
        assert gateway.approve(b.action_request_id)["outcome"] == "Executed"
        assert gateway.reject(permit.get_status(c.action_request_id or ""))["outcome"] == "Rejected"
    with pytest.raises(LookupError):
        gateway.approve("00000000-0000-0000-0000-000000000009")


# ---------------------------------------------------------------- receipts and safety


def test_receipts_form_a_chain(gateway: FakeGateway) -> None:
    with gateway.client(AGENT) as permit:
        for index, amount in enumerate((100, 9000, 750)):
            permit.request_action("Refund.Issue", refund(amount), idempotency_key=f"chain-key-{index:03d}")
    chain = gateway.receipts
    assert [r["sequenceNumber"] for r in chain] == [0, 1, 2]
    assert [r["kind"] for r in chain] == ["EXECUTION", "DECISION", "DECISION"]
    assert chain[0]["previousReceiptHash"] is None
    assert chain[1]["previousReceiptHash"] == chain[0]["receiptHash"]
    assert chain[2]["previousReceiptHash"] == chain[1]["receiptHash"]
    assert chain[1]["reasonCode"] == "POLICY_DENY" and len({r["receiptHash"] for r in chain}) == 3


def test_an_agent_that_keeps_being_denied_is_quarantined() -> None:
    gateway = FakeGateway(agents=[AGENT, "bystander"], deny_breaker_max=3)
    with gateway.client(AGENT) as permit, gateway.client("bystander") as other:
        codes = [
            permit.request_action("Refund.Issue", refund(9000 + n), idempotency_key=f"probe-key-{n:03d}").reason_code
            for n in range(5)
        ]
        assert codes == ["POLICY_DENY"] * 3 + ["AGENT_QUARANTINED"] * 2
        assert gateway.is_quarantined(AGENT)
        # even a request policy would allow is refused, and other agents are unaffected
        assert (
            permit.request_action("Refund.Issue", refund(10), idempotency_key="probe-key-ok1").reason_code
            == "AGENT_QUARANTINED"
        )
        assert other.request_action("Refund.Issue", refund(10), idempotency_key="probe-key-ok2").executed
        gateway.lift_quarantine(AGENT)
        assert permit.request_action("Refund.Issue", refund(10), idempotency_key="probe-key-ok3").executed


def test_unresolved_callers_cannot_squat_a_key_or_grow_the_chain(gateway: FakeGateway) -> None:
    with gateway.client("rogue-agent") as rogue:
        rogue.request_action("Refund.Issue", refund(100), idempotency_key="squat-key-001")
    assert gateway.receipts == []
    gateway.register_agent("rogue-agent")
    with gateway.client("rogue-agent") as now_registered:
        result = now_registered.request_action("Refund.Issue", refund(100), idempotency_key="squat-key-001")
    assert result.executed and not result.replayed


def test_custom_executor_results(gateway: FakeGateway) -> None:
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    gateway.register_action(
        {"actionId": "Vendor.Lookup", "requestSchema": {"type": "object"}},
        lambda action, parameters: Execution("V-1001", {"name": "Acme", "code": parameters["vendorCode"]}),
    )
    gateway.register_action({"actionId": "Plain.Dict", "requestSchema": {"type": "object"}}, lambda a, p: {"ok": 1})
    gateway.register_action({"actionId": "Returns.Nothing", "requestSchema": {"type": "object"}}, lambda a, p: None)
    gateway.register_action({"actionId": "No.Executor", "targetSystem": "CRM", "requestSchema": {"type": "object"}})
    with gateway.client(AGENT) as permit:
        lookup = permit.request_action("Vendor.Lookup", {"vendorCode": "V-1001"}, idempotency_key="executor-key-1")
        assert (lookup.target_resource_id, lookup.result) == ("V-1001", {"name": "Acme", "code": "V-1001"})
        assert permit.request_action("Plain.Dict", {}, idempotency_key="executor-key-2").result == {"ok": 1}
        assert permit.request_action("Returns.Nothing", {}, idempotency_key="executor-key-3").result == {"ok": True}
        # With no executor the action is recorded as run, the way the gateway's sandbox adapter does it.
        sandboxed = permit.request_action("No.Executor", {}, idempotency_key="executor-key-4")
        assert sandboxed.executed and sandboxed.receipt is not None and sandboxed.receipt.kind == "EXECUTION"
        resource_id = "SBX-" + (sandboxed.action_request_id or "").replace("-", "")[:12].upper()
        assert sandboxed.target_resource_id == resource_id and len(resource_id) == 16
        assert isinstance(sandboxed.result, dict) and sandboxed.result["sandbox"] is True
        assert (sandboxed.result["actionId"], sandboxed.result["targetSystem"]) == ("No.Executor", "CRM")
        assert sandboxed.result["resourceId"] == resource_id and "No real downstream" in sandboxed.result["note"]
    assert [action for action, _ in gateway.executions][-2:] == ["Returns.Nothing", "No.Executor"]
    with pytest.raises(ValueError):
        gateway.register_action({"displayName": "no id"})


# ---------------------------------------------------------------- admin and MCP


def test_agent_registration_endpoint(gateway: FakeGateway) -> None:
    http = httpx.Client(transport=gateway.transport(), base_url=gateway.base_url)
    created = http.put(
        "/api/admin/agents/demo-agent", json={"agentId": "x", "displayName": "Demo Agent", "enabled": True}
    )
    assert created.status_code == 200 and created.json()["agentId"] == "demo-agent"
    missing = http.put("/api/admin/agents/nameless", json={"enabled": True})
    assert missing.status_code == 400 and missing.json()["errors"] == {"displayName": ["A display name is required."]}
    with gateway.client("Demo-Agent") as permit:  # agent ids are matched case-insensitively
        assert permit.request_action("Refund.Issue", refund(), idempotency_key="registered-key-1").executed
    http.put("/api/admin/agents/demo-agent", json={"displayName": "Demo Agent", "enabled": False})
    with gateway.client("demo-agent") as permit:
        assert (
            permit.request_action("Refund.Issue", refund(), idempotency_key="registered-key-2").reason_code
            == "AGENT_NOT_REGISTERED"
        )


def test_mcp_front_door(gateway: FakeGateway) -> None:
    status, body = rpc(gateway, "initialize", {"protocolVersion": "2025-06-18"})
    assert status == 200 and body["result"]["protocolVersion"] == "2025-06-18"
    assert body["result"]["serverInfo"]["name"] == "AgentPermit" and "tools" in body["result"]["capabilities"]
    assert rpc(gateway, "initialize")[1]["result"]["protocolVersion"] == "2024-11-05"
    assert rpc(gateway, "ping")[1]["result"] == {}
    assert rpc(gateway, "notifications/initialized", request_id=None) == (202, None)
    assert rpc(gateway, "does/notExist")[1]["error"]["code"] == -32601

    tools = rpc(gateway, "tools/list")[1]["result"]["tools"]
    assert [t["name"] for t in tools] == sorted(catalog.action_ids(), key=str.lower)
    schema = next(t for t in tools if t["name"] == "Refund.Issue")["inputSchema"]
    assert "idempotencyKey" in schema["required"] and schema["properties"]["idempotencyKey"]["minLength"] == 8

    status, _, _ = gateway.handle("GET", "/mcp", {}, b"")
    assert status == 405


def test_mcp_tools_call_goes_through_the_same_pipeline(gateway: FakeGateway) -> None:
    def call(arguments: dict[str, Any], name: str = "Refund.Issue") -> Any:
        return rpc(gateway, "tools/call", {"name": name, "arguments": arguments})[1]["result"]

    governed = call({**refund(100), "agentId": AGENT, "idempotencyKey": "mcp-key-0001"})
    assert governed["isError"] is False
    decision = json.loads(governed["content"][0]["text"])
    assert decision["decision"] == "ALLOW" and decision["status"] == "SUCCEEDED"

    assert "idempotencyKey is required" in call({**refund(100), "agentId": AGENT})["content"][0]["text"]
    # The tool schema does not declare agentId, yet the gateway requires it in the arguments.
    no_agent = call({**refund(100), "idempotencyKey": "mcp-key-0002"})
    assert no_agent["isError"] is True and "agentId is required" in no_agent["content"][0]["text"]
    assert call({}, name="Nope.Tool")["content"][0]["text"] == "Unknown tool 'Nope.Tool'."
    assert rpc(gateway, "tools/call", {"arguments": {}})[1]["error"]["code"] == -32602
    assert len(gateway.executions) == 1

    batch_status, batch = post(
        gateway,
        "/mcp",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": "b", "method": "tools/list"},
        ],
    )
    assert batch_status == 200 and [m["id"] for m in batch] == [1, "b"]


def test_unknown_routes_are_404(gateway: FakeGateway) -> None:
    for method, path in (("GET", "/nope"), ("DELETE", "/api/actions/request"), ("GET", "/api/actions/not-a-guid")):
        status, _, payload = gateway.handle(method, path, {}, b"")
        assert status == 404 and json.loads(payload)["code"] == "NOT_FOUND"
    assert gateway.handle("GET", "/health/live", {}, b"")[0] == 200


# ---------------------------------------------------------------- over a real socket


def test_served_over_http(gateway: FakeGateway) -> None:
    with serve(gateway) as running, AgentPermitClient(running.url, agent_id=AGENT) as permit:
        assert httpx.get(running.url + "/health/live").status_code == 200
        allowed = permit.request_action("Refund.Issue", refund(100), idempotency_key="socket-key-001")
        pending = permit.request_action("Refund.Issue", refund(750), idempotency_key="socket-key-002")
        assert allowed.outcome is Outcome.EXECUTED and pending.pending_approval
        gateway.approve(pending)
        assert permit.wait_for_outcome(pending, timeout=5, poll_interval=0.05).executed
        assert {a.action_id for a in permit.list_actions()} == set(catalog.action_ids())
        # a dropped connection is retried with the same request, and the action still runs once
        gateway.fail_next(1, exception=RuntimeError("drop"), after_processing=True)
        permit._sleep = lambda seconds: None
        dropped = permit.request_action("Refund.Issue", refund(120), idempotency_key="socket-key-003")
        assert dropped.executed and dropped.replayed
    assert len(gateway.executions) == 3


def test_server_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--help"])
    assert stopped.value.code == 0 and "TEST DOUBLE" not in capsys.readouterr().err
