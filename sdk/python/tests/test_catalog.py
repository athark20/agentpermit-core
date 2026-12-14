"""Every domain, every action: the gateway's catalogue through the test double and the client."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentpermit import AgentPermitClient, Outcome
from agentpermit.catalog import validate_parameters
from agentpermit.testing import BASELINE_POLICY, REFUND_ACTION, FakeGateway, catalog
from agentpermit.testing.server import build_gateway

SDK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SDK_ROOT.parents[1]
PACKAGED = SDK_ROOT / "src" / "agentpermit" / "testing" / "data" / "registry.json"
inside_the_repository = pytest.mark.skipif(
    not (REPO_ROOT / "config" / "catalog").is_dir(), reason="runs inside the agentpermit-core repository"
)

AGENT = "catalog-agent"
ALL = catalog.definitions()
IDS = [str(item["actionId"]) for item in ALL]
SAMPLE_POLICY = catalog.sample_policy()
# Actions whose only rule in the sample policy is the one made from their consequence tier.
TIER_RULED = {str(rule["actionId"]): rule for rule in SAMPLE_POLICY["rules"] if str(rule["id"]).startswith("sample-")}


def by_tier(*tiers: str) -> list[dict[str, Any]]:
    return [item for item in ALL if item["actionId"] in TIER_RULED and catalog.consequence_tier(item) in tiers]


def ids_of(items: list[dict[str, Any]]) -> list[str]:
    return [str(item["actionId"]) for item in items]


def key(label: str, action_id: str) -> str:
    return f"{label}-{action_id.lower()}"


def client(gateway: FakeGateway) -> AgentPermitClient:
    permit = gateway.client(AGENT)
    permit._sleep = lambda seconds: None
    return permit


# ---------------------------------------------------------------- kept in step with the repo


@inside_the_repository
def test_the_packaged_catalogue_is_the_gateways_registry() -> None:
    bundle = json.loads(PACKAGED.read_text(encoding="utf-8"))
    on_disk = {"config/first-action.json"}
    on_disk |= {path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "config" / "finance").glob("*.json")}
    on_disk |= {path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "config" / "catalog").rglob("*.json")}

    sources = [entry["source"] for entry in bundle["actions"]]
    assert set(sources) == on_disk and len(sources) == len(on_disk)
    for entry in bundle["actions"]:
        on_file = json.loads((REPO_ROOT / entry["source"]).read_text(encoding="utf-8"))
        assert on_file == entry["definition"], f"{entry['source']} changed: run scripts/sync_catalog.py"

    # What the gateway registers at startup: its explicit files, then everything under the catalogue folder.
    settings = REPO_ROOT / "backend" / "src" / "AgentPermit.Gateway" / "appsettings.json"
    registry = json.loads(settings.read_text(encoding="utf-8"))["Registry"]
    explicit = {"config/" + path[len("seed/") :] for path in registry["ActionDefinitionFiles"]}
    assert explicit == {source for source in sources if not source.startswith("config/catalog/")}
    assert registry["ActionDefinitionDirectories"] == ["seed/catalog"]

    for policy in bundle["policies"].values():
        assert json.loads((REPO_ROOT / policy["source"]).read_text(encoding="utf-8")) == policy["snapshot"]


@inside_the_repository
def test_the_sync_script_agrees() -> None:
    script = SDK_ROOT / "scripts" / "sync_catalog.py"
    done = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr


@inside_the_repository
def test_the_developer_guide_lists_the_domains_as_they_are() -> None:
    guide = (REPO_ROOT / "docs" / "PRO-CODE.md").read_text(encoding="utf-8")
    spelled = {
        "Identity and access": "IdentityAccess",
        "Customer service": "CustomerService",
        "Cloud operations": "CloudOps",
        "Data": "DataOps",
        "IT service management": "ITSM",
    }
    listed: dict[str, int] = {}
    for label, count, examples in re.findall(r"^\| ([A-Za-z ]+) \| (\d+) \| (`.+`) \|$", guide, flags=re.MULTILINE):
        domain = spelled.get(label, label)
        listed[domain] = int(count)
        assert set(re.findall(r"`([^`]+)`", examples)) <= set(catalog.action_ids(domain=domain)), label
    assert listed == catalog.domains()
    assert f"It starts with {len(ALL)}:" in guide and f"across {len(listed)} domains" in guide
    assert f"starts with all {len(ALL)} actions registered" in guide


# ---------------------------------------------------------------- what is in it


def test_every_domain_is_there() -> None:
    domains = catalog.domains()
    expected = {
        "Banking",
        "Healthcare",
        "Finance",
        "HR",
        "IdentityAccess",
        "Procurement",
        "CustomerService",
        "DataOps",
        "CloudOps",
        "Sales",
        "Government",
        "ITSM",
        "Treasury",
        "Communications",
    }
    assert expected <= set(domains)
    assert sum(domains.values()) == len(ALL) and len(ALL) >= 71
    assert list(domains.values()) == sorted(domains.values(), reverse=True)  # largest first
    assert all(catalog.action_ids(domain=name) for name in domains)


def test_definitions_are_well_formed() -> None:
    assert len({action_id.lower() for action_id in IDS}) == len(IDS)
    for item in ALL:
        name = item["actionId"]
        for field in ("displayName", "domain", "risk", "targetSystem"):
            assert str(item[field]).strip(), f"{name} has no {field}"
        assert item["consequenceTier"] in catalog.TIERS, name
        schema = item["requestSchema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False, name
        assert schema["required"], name
        # Extras are refused, so a required name the schema does not describe can never be satisfied.
        assert set(schema["required"]) <= set(schema["properties"]), name


def test_filters_and_lookups() -> None:
    banking = catalog.definitions(domain="banking")
    assert banking and all(item["domain"] == "Banking" for item in banking)
    assert catalog.action_ids(domain="Customer Service") == catalog.action_ids(domain="CustomerService")
    assert "Refund.Issue" in catalog.action_ids(domain="customer-service")
    critical = catalog.definitions(tier="critical")
    assert critical and all(item["consequenceTier"] == "CRITICAL" for item in critical)
    both = catalog.action_ids(domain="Healthcare", tier="CRITICAL")
    assert both == ["MedicalRecord.Release", "Prescription.Issue"]
    assert sum(len(catalog.definitions(tier=tier)) for tier in catalog.TIERS) == len(ALL)

    assert catalog.definition("refund.issue") == REFUND_ACTION
    with pytest.raises(LookupError, match=r"Nope\.Action"):
        catalog.definition("Nope.Action")
    with pytest.raises(ValueError, match="unknown domain 'Insurance'"):
        catalog.definitions(domain="Insurance")
    with pytest.raises(ValueError, match="unknown tier"):
        catalog.action_ids(tier="SEVERE")


def test_what_it_returns_is_yours_to_change() -> None:
    first = catalog.definition("Card.Block")
    first["requestSchema"]["properties"].clear()
    catalog.definitions()[0]["actionId"] = "Changed"
    policy = catalog.sample_policy()
    policy["rules"].clear()
    assert catalog.definition("Card.Block")["requestSchema"]["properties"]
    assert catalog.definitions()[0]["actionId"] == IDS[0] and catalog.sample_policy()["rules"]


def test_a_gateway_never_alters_the_packaged_catalogue() -> None:
    before = json.dumps(catalog.definitions(), sort_keys=True)
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    gateway.register_action({**catalog.definition("Card.Block"), "displayName": "Changed", "requestSchema": {}})
    with client(gateway) as permit:
        permit.list_actions()
        for item in ALL:
            permit.request_action(
                item["actionId"], catalog.sample_parameters(item), idempotency_key=key("untouched", item["actionId"])
            )
    assert json.dumps(catalog.definitions(), sort_keys=True) == before
    assert FakeGateway(agents=[AGENT]).client(AGENT).list_actions(only=["Card.Block"])[0].description != "Changed"


@pytest.mark.parametrize(
    ("definition", "tier"),
    [
        ({"consequenceTier": "low"}, "LOW"),
        ({"consequenceTier": " Critical ", "risk": "Read"}, "CRITICAL"),
        ({"consequenceTier": "SEVERE", "risk": "Read"}, "HIGH"),  # an unknown tier is not read as a mild one
        ({"consequenceTier": "", "risk": "Read"}, "HIGH"),
        ({"risk": "Read"}, "LOW"),
        ({"risk": "lookup"}, "LOW"),
        ({"risk": "PII"}, "MEDIUM"),
        ({"risk": "Financial"}, "HIGH"),
        ({"risk": "critical"}, "CRITICAL"),
        ({"risk": "Reputational"}, "HIGH"),  # a label the gateway does not know
        ({"consequenceTier": 3, "risk": "Read"}, "LOW"),  # not text: ignored, the label decides
        ({}, "HIGH"),
    ],
)
def test_consequence_tier_follows_the_gateways_rules(definition: dict[str, Any], tier: str) -> None:
    assert catalog.consequence_tier(definition) == tier


# ---------------------------------------------------------------- sample parameters


@pytest.mark.parametrize("definition", ALL, ids=IDS)
def test_sample_parameters_fit_the_schema(definition: dict[str, Any]) -> None:
    schema = definition["requestSchema"]
    minimal = catalog.sample_parameters(definition)
    everything = catalog.sample_parameters(definition["actionId"], include_optional=True)

    assert set(minimal) == set(schema["required"]) and set(everything) == set(schema["properties"])
    assert validate_parameters(schema, minimal) == [] and validate_parameters(schema, everything) == []
    assert catalog.sample_parameters(schema) == minimal  # a bare schema works as well as a definition


def test_sample_parameters_for_schemas_outside_the_catalogue() -> None:
    schema = {
        "type": "object",
        "required": ["ticketId", "priority", "tags", "owner", "pin", "ratio", "count", "flag", "nothing", "free"],
        "properties": {
            "ticketId": {"type": "string", "minLength": 20},
            "priority": {"enum": ["P2", "P1"]},
            "tags": {"type": "array", "items": {"type": "string", "maxLength": 4}},
            "owner": {"type": "object", "required": ["email"], "properties": {"email": {"type": "string"}}},
            "pin": {"type": "string", "minLength": 4, "maxLength": 4},
            "ratio": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
            "count": {"type": "integer", "minimum": 1000},
            "flag": {"type": "boolean"},
            "nothing": {"type": "null"},
            "free": {},
            "optional": {"type": "string"},
        },
    }
    sample = catalog.sample_parameters(schema)
    assert validate_parameters(schema, sample) == []
    assert sample["ticketId"] == "TICKET-1001xxxxxxxxx" and sample["pin"] == "Samp" and sample["priority"] == "P2"
    assert sample["tags"] == ["Samp"] and sample["owner"] == {"email": "Sample email"}
    assert sample["count"] == 1000 and sample["flag"] is True and sample["nothing"] is None
    assert sample["ratio"] == 0.5  # the middle of a range too narrow for the usual values
    assert "optional" not in sample and "optional" in catalog.sample_parameters(schema, include_optional=True)

    # A required name the schema does not describe is still sent, as text.
    assert catalog.sample_parameters({"type": "object", "required": ["caseRef"]}) == {"caseRef": "CASE-1001"}
    assert catalog.sample_parameters({"requestSchema": None}) == {}


# ---------------------------------------------------------------- a fresh gateway


def test_a_fresh_gateway_registers_the_whole_catalogue() -> None:
    gateway = FakeGateway(agents=[AGENT])
    with client(gateway) as permit:
        listed = {spec.action_id: spec for spec in permit.list_actions()}
    assert set(listed) == set(IDS)
    for item in ALL:
        spec = listed[item["actionId"]]
        assert spec.parameters_schema == item["requestSchema"] and spec.description == item["displayName"]
        assert list(spec.required) == item["requestSchema"]["required"]


@pytest.mark.parametrize("definition", ALL, ids=IDS)
def test_a_fresh_gateway_denies_whatever_has_no_rule(definition: dict[str, Any]) -> None:
    action_id = definition["actionId"]
    gateway = FakeGateway(agents=[AGENT])
    with client(gateway) as permit:
        result = permit.request_action(
            action_id, catalog.sample_parameters(definition), idempotency_key=key("fresh", action_id)
        )
    if action_id == "Refund.Issue":  # the one action the seeded policy has rules for
        assert result.executed
        return
    assert result.outcome is Outcome.DENIED and result.reason_code == "POLICY_DENY"
    assert result.reason == "No rule matched; default decision applied."
    assert result.receipt is not None and result.receipt.kind == "DECISION"
    assert gateway.executions == []


@pytest.mark.parametrize("definition", ALL, ids=IDS)
def test_parameters_are_checked_against_each_actions_schema(definition: dict[str, Any]) -> None:
    action_id = definition["actionId"]
    good = catalog.sample_parameters(definition)
    first = definition["requestSchema"]["required"][0]
    attempts = {
        "missing": {name: value for name, value in good.items() if name != first},
        "extra": {**good, "notInTheSchema": "x"},
        "type": {**good, first: [good[first]]},
    }
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    with client(gateway) as permit:
        for label, parameters in attempts.items():
            result = permit.request_action(action_id, parameters, idempotency_key=key(label, action_id))
            assert result.outcome is Outcome.DENIED and result.reason_code == "INVALID_PARAMETERS", label
    assert gateway.executions == []


# ---------------------------------------------------------------- the sample policy


def test_the_sample_policy_has_a_rule_for_every_action() -> None:
    rules = SAMPLE_POLICY["rules"]
    assert {str(rule["actionId"]) for rule in rules} == set(IDS)
    assert len({rule["id"] for rule in rules}) == len(rules)
    assert len({rule["priority"] for rule in rules}) == len(rules)
    assert SAMPLE_POLICY["defaultDecision"] == "DENY"
    for rule in rules:
        if rule["decision"] == "REQUIRE_APPROVAL":
            assert rule["approverRoles"], rule["id"]
        else:
            assert "requiredApprovals" not in rule, rule["id"]

    # The tier decides the rule for everything the repository's own example does not cover.
    assert len(TIER_RULED) == len(IDS) - 6
    for item in ALL:
        rule = TIER_RULED.get(item["actionId"])
        if rule is None:
            continue
        tier = catalog.consequence_tier(item)
        expected = {
            "LOW": ("ALLOW", None),
            "MEDIUM": ("ALLOW", None),
            "HIGH": ("REQUIRE_APPROVAL", None),
            "CRITICAL": ("REQUIRE_APPROVAL", 2),
        }
        assert (rule["decision"], rule.get("requiredApprovals")) == expected[tier], item["actionId"]
        if tier in ("HIGH", "CRITICAL"):
            assert rule["approverRoles"] == [f"{item['domain']}Approver"]


def test_the_sample_policy_keeps_the_repositorys_refund_and_finance_rules() -> None:
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    payment = catalog.sample_parameters("Payment.Issue")
    refund = catalog.sample_parameters("Refund.Issue")
    cases: list[tuple[str, dict[str, Any], Outcome]] = [
        ("Refund.Issue", {**refund, "amount": 100}, Outcome.EXECUTED),
        ("Refund.Issue", {**refund, "amount": 750}, Outcome.PENDING_APPROVAL),
        ("Refund.Issue", {**refund, "amount": 3000}, Outcome.DENIED),
        ("Payment.Issue", {**payment, "amount": 1000}, Outcome.EXECUTED),
        ("Payment.Issue", {**payment, "amount": 5000}, Outcome.PENDING_APPROVAL),
        ("Payment.Issue", {**payment, "amount": 25000}, Outcome.DENIED),
        ("Vendor.UpdateBankDetails", catalog.sample_parameters("Vendor.UpdateBankDetails"), Outcome.PENDING_APPROVAL),
        ("Vendor.Lookup", catalog.sample_parameters("Vendor.Lookup"), Outcome.EXECUTED),
        ("Invoice.Lookup", catalog.sample_parameters("Invoice.Lookup"), Outcome.EXECUTED),
        ("Invoice.Approve", catalog.sample_parameters("Invoice.Approve", include_optional=True), Outcome.EXECUTED),
    ]
    with client(gateway) as permit:
        for number, (action_id, parameters, outcome) in enumerate(cases):
            result = permit.request_action(action_id, parameters, idempotency_key=f"finance-case-{number}")
            assert result.outcome is outcome, (action_id, parameters, result.describe())
            assert result.policy_code == "AgentPermit.CatalogSample" and result.policy_version == "1.0.0"
    assert [action for action, _ in gateway.executions] == [
        "Refund.Issue",
        "Payment.Issue",
        "Vendor.Lookup",
        "Invoice.Lookup",
        "Invoice.Approve",
    ]


@pytest.mark.parametrize("definition", by_tier("LOW", "MEDIUM"), ids=ids_of(by_tier("LOW", "MEDIUM")))
def test_low_and_medium_actions_run_unattended(definition: dict[str, Any]) -> None:
    action_id = definition["actionId"]
    parameters = catalog.sample_parameters(definition)
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    with client(gateway) as permit:
        result = permit.request_action(action_id, parameters, idempotency_key=key("allow", action_id))
        again = permit.request_action(action_id, parameters, idempotency_key=key("allow", action_id))

    assert result.outcome is Outcome.EXECUTED and result.reason_code == "POLICY_ALLOW"
    assert result.receipt is not None and result.receipt.kind == "EXECUTION"
    # No target system is connected in the test double: the action is recorded, sandbox style.
    assert isinstance(result.result, dict) and result.result["sandbox"] is True
    assert result.result["targetSystem"] == definition["targetSystem"] and result.result["actionId"] == action_id
    assert (result.target_resource_id or "").startswith("SBX-") and result.result[
        "resourceId"
    ] == result.target_resource_id
    assert again.replayed and again.action_request_id == result.action_request_id
    assert gateway.executions == [(action_id, parameters)]


@pytest.mark.parametrize("definition", by_tier("HIGH"), ids=ids_of(by_tier("HIGH")))
def test_high_actions_wait_for_one_approver(definition: dict[str, Any]) -> None:
    action_id = definition["actionId"]
    parameters = catalog.sample_parameters(definition)
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    with client(gateway) as permit:
        pending = permit.request_action(action_id, parameters, idempotency_key=key("approve", action_id))
        assert pending.outcome is Outcome.PENDING_APPROVAL and pending.reason_code == "POLICY_REQUIRE_APPROVAL"
        assert pending.reason == "Sample policy: HIGH consequence actions need one approver."
        assert gateway.executions == []
        (waiting,) = gateway.pending_approvals()
        assert waiting["approverRole"] == f"{definition['domain']}Approver" and waiting["requiredApprovals"] == 1

        assert gateway.approve(pending, approver="lead@example.com")["outcome"] == "Executed"
        final = permit.wait_for_outcome(pending, timeout=5, poll_interval=0.01)
    assert final.outcome is Outcome.EXECUTED and (final.target_resource_id or "").startswith("SBX-")
    assert final.receipt is not None and final.receipt.kind == "EXECUTION"
    assert gateway.executions == [(action_id, parameters)]


@pytest.mark.parametrize("definition", by_tier("CRITICAL"), ids=ids_of(by_tier("CRITICAL")))
def test_critical_actions_wait_for_two_different_approvers(definition: dict[str, Any]) -> None:
    action_id = definition["actionId"]
    parameters = catalog.sample_parameters(definition)
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    with client(gateway) as permit:
        pending = permit.request_action(action_id, parameters, idempotency_key=key("two", action_id))
        assert pending.outcome is Outcome.PENDING_APPROVAL
        assert pending.reason == "Sample policy: CRITICAL consequence actions need two different approvers."
        (waiting,) = gateway.pending_approvals()
        assert waiting["requiredApprovals"] == 2 and waiting["approvedBy"] == []

        first = gateway.approve(pending, approver="first@example.com")
        assert (first["httpStatus"], first["outcome"]) == (202, "ApprovalRecorded")
        assert (first["approvalsReceived"], first["approvalsRequired"]) == (1, 2)
        assert permit.get_status(pending.action_request_id or "").outcome is Outcome.PENDING_APPROVAL
        assert gateway.executions == []

        same_person = gateway.approve(pending, approver="First@Example.com")
        assert (same_person["httpStatus"], same_person["outcome"]) == (409, "AlreadyApprovedByYou")
        assert gateway.executions == []

        second = gateway.approve(pending, approver="second@example.com")
        assert (second["httpStatus"], second["outcome"]) == (200, "Executed")
        final = permit.wait_for_outcome(pending, timeout=5, poll_interval=0.01)
    assert final.outcome is Outcome.EXECUTED and gateway.executions == [(action_id, parameters)]


@pytest.mark.parametrize("domain", list(catalog.domains()))
def test_a_rejection_stops_an_action_in_every_domain(domain: str) -> None:
    waiting = [item for item in catalog.definitions(domain=domain) if item["actionId"] in TIER_RULED]
    waiting = [item for item in waiting if catalog.consequence_tier(item) in ("HIGH", "CRITICAL")]
    assert waiting, f"{domain} has no action that needs approval in the sample policy"
    gateway = FakeGateway(agents=[AGENT], policy=SAMPLE_POLICY)
    with client(gateway) as permit:
        for item in waiting:
            pending = permit.request_action(
                item["actionId"], catalog.sample_parameters(item), idempotency_key=key("reject", item["actionId"])
            )
            assert pending.pending_approval
            assert gateway.reject(pending, approver="lead@example.com")["outcome"] == "Rejected"
            assert permit.wait_for_outcome(pending, timeout=5, poll_interval=0.01).outcome is Outcome.REJECTED
    assert gateway.executions == [] and gateway.pending_approvals() == []


@pytest.mark.parametrize("posture", ["OBSERVE", "WARN"])
def test_warm_up_never_opens_a_high_consequence_action(posture: str) -> None:
    """A new agent in warm-up is watched, not blocked, on mild actions only."""
    opened, held = [], []
    for item in ALL:
        if item["actionId"] == "Refund.Issue":
            continue
        gateway = FakeGateway(policy=BASELINE_POLICY)  # no rule for the action: the policy says deny
        gateway.register_agent(AGENT, enforcement_posture=posture)
        with client(gateway) as permit:
            result = permit.request_action(
                item["actionId"], catalog.sample_parameters(item), idempotency_key=key("warmup", item["actionId"])
            )
        tier = catalog.consequence_tier(item)
        if tier in ("LOW", "MEDIUM"):
            assert result.outcome is Outcome.EXECUTED, item["actionId"]
            assert result.enforcement_mode == ("WARNED" if posture == "WARN" else "OBSERVED")
            assert result.computed_decision == "DENY"  # reported only when warm-up changed the answer
            assert "Would have been DENY" in (result.reason or "") and tier in (result.reason or "")
            opened.append(item["actionId"])
        else:
            assert result.outcome is Outcome.DENIED and result.enforcement_mode == "ENFORCED", item["actionId"]
            assert result.computed_decision is None and gateway.executions == []
            held.append(item["actionId"])
    assert len(opened) == len(by_tier("LOW", "MEDIUM")) + 3  # plus the three mild seeded finance actions
    assert set(held) >= {"FundsTransfer.International", "Prescription.Issue", "AccessGrant.Privileged"}


def test_an_action_without_a_tier_is_treated_as_high() -> None:
    gateway = FakeGateway(policy=BASELINE_POLICY, actions=[])
    gateway.register_action({"actionId": "Mystery.Do", "requestSchema": {"type": "object"}})
    gateway.register_action({"actionId": "Order.Lookup", "risk": "Read", "requestSchema": {"type": "object"}})
    gateway.register_agent(AGENT, enforcement_posture="OBSERVE")
    with client(gateway) as permit:
        assert permit.request_action("Mystery.Do", {}, idempotency_key="tierless-1").outcome is Outcome.DENIED
        looked_up = permit.request_action("Order.Lookup", {}, idempotency_key="tierless-2")
    assert looked_up.executed and looked_up.enforcement_mode == "OBSERVED"


# ---------------------------------------------------------------- policy over HTTP


def test_policy_can_be_read_and_published_over_http() -> None:
    gateway = FakeGateway(agents=[AGENT])
    http = httpx.Client(base_url=gateway.base_url, transport=gateway.transport())
    before = http.get("/api/policies/active").json()
    assert before["policyCode"] == BASELINE_POLICY["policyCode"] and before["ruleCount"] == 3
    assert before["defaultDecision"] == "DENY" and before["signed"] is False
    assert [rule["id"] for rule in before["rules"]] == [rule["id"] for rule in BASELINE_POLICY["rules"]]

    published = http.post("/api/policies/publish", json=SAMPLE_POLICY, headers={"X-Agent-Client-Id": "ops"})
    assert published.status_code == 200
    answer = published.json()
    assert answer["policyCode"] == "AgentPermit.CatalogSample" and answer["version"] == "1.0.0"
    assert len(answer["hash"]) == 64 and answer["signed"] is False and answer["publishedAtUtc"]
    active = http.get("/api/policies/active").json()
    assert active["ruleCount"] == len(SAMPLE_POLICY["rules"]) and active["publisher"] == "ops"
    assert active["hash"] == answer["hash"] != before["hash"]
    two_person = next(rule for rule in active["rules"] if rule["actionId"] == "Contract.Sign")
    assert two_person["requiredApprovals"] == 2 and two_person["approverRoles"] == ["ProcurementApprover"]

    with client(gateway) as permit:
        block = permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="published-1"
        )
        assert block.pending_approval and block.policy_code == "AgentPermit.CatalogSample"

        # What "active" reports can be published back: this is how a policy is restored.
        restore = {name: before[name] for name in ("policyCode", "version", "defaultDecision", "rules")}
        assert http.post("/api/policies/publish", json=restore).status_code == 200
        assert http.get("/api/policies/active").json()["hash"] == before["hash"]
        denied = permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="published-2"
        )
        assert denied.denied and denied.policy_version == BASELINE_POLICY["version"]
    http.close()


@pytest.mark.parametrize(
    ("authored", "detail"),
    [
        ([], "The request body must be a policy snapshot (a JSON object)."),
        ({"version": "1", "rules": [{"id": "r", "decision": "ALLOW"}]}, "policyCode is required."),
        ({"policyCode": "P", "rules": [{"id": "r", "decision": "ALLOW"}]}, "version is required."),
        ({"policyCode": "P", "version": "1", "rules": []}, "at least one rule is required."),
        (
            {
                "policyCode": "P",
                "version": "1",
                "defaultDecision": "MAYBE",
                "rules": [{"id": "r", "decision": "ALLOW"}],
            },
            "invalid defaultDecision 'MAYBE'.",
        ),
        ({"policyCode": "P", "version": "1", "rules": [{"decision": "ALLOW"}]}, "every rule needs an id."),
        (
            {"policyCode": "P", "version": "1", "rules": [{"id": "r", "decision": "allow"}]},
            "rule 'r': invalid decision 'allow'.",
        ),
        (
            {"policyCode": "P", "version": "1", "rules": [{"id": "r", "decision": "DENY", "requiredApprovals": 2}]},
            "rule 'r': requiredApprovals only applies to REQUIRE_APPROVAL rules.",
        ),
        (
            {
                "policyCode": "P",
                "version": "1",
                "rules": [{"id": "r", "decision": "REQUIRE_APPROVAL", "requiredApprovals": 6}],
            },
            "rule 'r': requiredApprovals must be between 1 and 5.",
        ),
        (
            {
                "policyCode": "P",
                "version": "1",
                "rules": [{"id": "r", "decision": "ALLOW", "conditions": [{"field": "amount", "operator": "above"}]}],
            },
            "rule 'r': invalid operator 'above'.",
        ),
    ],
)
def test_publishing_refuses_what_the_gateway_refuses(authored: Any, detail: str) -> None:
    gateway = FakeGateway(agents=[AGENT])
    http = httpx.Client(base_url=gateway.base_url, transport=gateway.transport())
    refused = http.post("/api/policies/publish", json=authored)
    assert refused.status_code == 400 and refused.headers["content-type"] == "application/problem+json"
    problem = refused.json()
    assert (problem["code"], problem["title"], problem["detail"]) == ("VALIDATION", "Invalid policy", detail)
    assert http.get("/api/policies/active").json()["policyCode"] == BASELINE_POLICY["policyCode"]  # unchanged
    http.close()


def test_publishing_a_limit_over_time_says_the_test_double_cannot_evaluate_it() -> None:
    gateway = FakeGateway(agents=[AGENT])
    windowed = {
        "field": "amount",
        "operator": "greaterThan",
        "value": 5000,
        "aggregate": {"function": "sum", "window": "PT24H", "groupBy": ["agentId"]},
    }
    authored = {"policyCode": "P", "version": "1", "rules": [{"id": "r", "decision": "DENY", "conditions": [windowed]}]}
    with httpx.Client(base_url=gateway.base_url, transport=gateway.transport()) as http:
        refused = http.post("/api/policies/publish", json=authored)
    assert refused.status_code == 400 and "not supported by the test double" in refused.json()["detail"]


def test_a_policy_outside_its_effective_window_falls_back_to_the_default() -> None:
    now = [1_800_000_000.0]
    gateway = FakeGateway(agents=[AGENT], clock=lambda: now[0])
    gateway.set_policy(
        {**SAMPLE_POLICY, "effectiveFrom": "2027-01-16T00:00:00Z", "effectiveTo": "2027-01-17T00:00:00Z"}
    )
    parameters = catalog.sample_parameters("LeaveRequest.Approve")
    with client(gateway) as permit:
        early = permit.request_action("LeaveRequest.Approve", parameters, idempotency_key="window-early")
        assert early.denied and "outside its effective window" in (early.reason or "")
        now[0] += 86400  # 2027-01-16T08:00:00Z
        assert permit.request_action("LeaveRequest.Approve", parameters, idempotency_key="window-inside").executed
        now[0] += 86400
        assert permit.request_action("LeaveRequest.Approve", parameters, idempotency_key="window-late").denied


# ---------------------------------------------------------------- the local server's options


def test_server_options_choose_the_policy_and_the_domains(tmp_path: Path) -> None:
    gateway, lines = build_gateway()
    assert (
        "Registered agents: demo-agent" in lines and f"Actions: {len(IDS)} across {len(catalog.domains())}" in lines[1]
    )
    assert lines[2].startswith("Policy: baseline")
    with gateway.client("demo-agent") as permit:
        assert {spec.action_id for spec in permit.list_actions()} == set(IDS)
        assert permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="server-option-1"
        ).denied

    gateway, lines = build_gateway(agents=["bank-agent"], policy="sample", only_domains=["banking", "HR", "Banking"])
    assert lines[0] == "Registered agents: bank-agent" and "Actions: 18 across 2 domains (Banking 11, HR 7)" in lines
    assert lines[2].startswith("Policy: sample")
    with gateway.client("bank-agent") as permit:
        assert {spec.action_id for spec in permit.list_actions()} == set(
            catalog.action_ids(domain="Banking") + catalog.action_ids(domain="HR")
        )
        assert permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="server-option-2"
        ).pending_approval
        refund = permit.request_action(
            "Refund.Issue", catalog.sample_parameters("Refund.Issue"), idempotency_key="server-option-3"
        )
        assert refund.denied and refund.reason_code == "UNKNOWN_ACTION"  # not one of the chosen domains

    own = tmp_path / "rules.json"
    own.write_text(json.dumps({"policyCode": "Mine", "version": "7", "defaultDecision": "ALLOW", "rules": []}))
    gateway, lines = build_gateway(policy=str(own))
    assert lines[2] == "Policy: rules.json: 0 rules, default ALLOW"
    with gateway.client("demo-agent") as permit:
        assert permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="server-option-4"
        ).executed


def test_server_options_explain_what_is_wrong(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="unknown domain 'Insurance'"):
        build_gateway(only_domains=["Insurance"])
    with pytest.raises(SystemExit, match="no file at"):
        build_gateway(policy=str(tmp_path / "missing.json"))
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    with pytest.raises(SystemExit, match="is not valid JSON"):
        build_gateway(policy=str(broken))
    not_a_policy = tmp_path / "action.json"
    not_a_policy.write_text(json.dumps(REFUND_ACTION))
    with pytest.raises(SystemExit, match="is not a policy snapshot"):
        build_gateway(policy=str(not_a_policy))
    limits = tmp_path / "limits.json"
    aggregate = {"field": "amount", "operator": "greaterThan", "value": 1, "aggregate": {"function": "sum"}}
    limits.write_text(json.dumps({"rules": [{"id": "r", "decision": "DENY", "conditions": [aggregate]}]}))
    with pytest.raises(SystemExit, match="not supported by the test double"):
        build_gateway(policy=str(limits))
