"""Every domain: what the gateway does with its whole action catalogue.

The test double ships a copy of the catalogue and claims to treat it as the gateway
does. These tests hold both to that, action by action. They never let a catalogue
action run: on a gateway nothing is connected behind ``BANKING_CORE`` or ``EHR`` until
someone connects it, so they stop at the decision, which is the part an agent sees.
"""

from __future__ import annotations

import warnings

import pytest

from agentpermit import GatewayError, Outcome, RetryPolicy
from agentpermit.testing import catalog

from .conftest import Backend, key

ALL = catalog.definitions()


def test_every_catalogue_action_is_registered_with_its_schema(backend: Backend) -> None:
    permit = backend.client(backend.new_agent())
    listed = {spec.action_id: spec for spec in permit.list_actions()}

    assert not sorted(set(item["actionId"] for item in ALL) - set(listed)), "actions the gateway does not list"
    differences = []
    for item in ALL:
        spec = listed[item["actionId"]]
        if spec.parameters_schema != item["requestSchema"] or spec.description != item["displayName"]:
            differences.append(item["actionId"])
    assert not differences, "the packaged catalogue is out of step with the gateway: run scripts/sync_catalog.py"


def test_each_action_checks_its_own_parameters(backend: Backend) -> None:
    surprises = []
    for domain in catalog.domains():
        # A fresh agent per domain: an agent that keeps being denied is quarantined.
        permit = backend.client(backend.new_agent())
        for item in catalog.definitions(domain=domain):
            good = catalog.sample_parameters(item)
            first = item["requestSchema"]["required"][0]
            incomplete = {name: value for name, value in good.items() if name != first}
            result = permit.request_action(item["actionId"], incomplete, idempotency_key=key("incomplete"))
            if result.outcome is not Outcome.DENIED or result.reason_code != "INVALID_PARAMETERS":
                surprises.append((item["actionId"], result.describe()))
    assert not surprises


def test_an_action_without_a_rule_is_denied_and_evidenced(backend: Backend) -> None:
    """A fresh gateway knows every action and lets none of them run until it has a rule."""
    active = backend.active_policy()
    ruled = {str(rule.get("actionId") or "").lower() for rule in active["rules"]}
    assert active["defaultDecision"] == "DENY" and "" not in ruled, "expects the seeded policy: deny by default"

    surprises, asked = [], 0
    for domain in catalog.domains():
        permit = backend.client(backend.new_agent())
        for item in catalog.definitions(domain=domain):
            if item["actionId"].lower() in ruled:
                continue
            asked += 1
            # A request the action's schema accepts, so the answer is the policy's and not the validator's.
            result = permit.request_action(
                item["actionId"], catalog.sample_parameters(item), idempotency_key=key("no-rule")
            )
            evidenced = result.receipt is not None and result.receipt.kind == "DECISION"
            if result.outcome is not Outcome.DENIED or result.reason_code != "POLICY_DENY" or not evidenced:
                surprises.append((item["actionId"], result.describe()))
    assert not surprises
    assert asked >= len(ALL) - len(ruled)


def test_the_sample_policy_puts_a_person_in_front_of_high_and_critical_actions(backend: Backend) -> None:
    sample = catalog.sample_policy()
    with backend.policy(sample):
        assert backend.active_policy()["ruleCount"] == len(sample["rules"])
        permit = backend.client(backend.new_agent())

        # HIGH consequence: one approver, who says no here.
        block = permit.request_action(
            "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key=key("sample-high")
        )
        assert block.outcome is Outcome.PENDING_APPROVAL and block.reason_code == "POLICY_REQUIRE_APPROVAL"
        assert block.policy_code == sample["policyCode"] and block.policy_version == sample["version"]
        waiting = backend.http.get(f"/api/approvals/{block.approval_request_id}").json()
        assert waiting["requiredApprovals"] == 1 and waiting["approverRole"] == "BankingApprover"
        assert backend.reject(block).json()["outcome"] == "Rejected"
        assert permit.wait_for_outcome(block, timeout=20, poll_interval=0.2).outcome is Outcome.REJECTED

        # CRITICAL consequence: two different approvers. One approval is not enough, the same
        # person cannot count twice, and a single rejection stops the action.
        override = permit.request_action(
            "SanctionsScreening.Override",
            catalog.sample_parameters("SanctionsScreening.Override"),
            idempotency_key=key("sample-critical"),
        )
        assert override.outcome is Outcome.PENDING_APPROVAL
        waiting = backend.http.get(f"/api/approvals/{override.approval_request_id}").json()
        assert waiting["requiredApprovals"] == 2 and waiting["approverRole"] == "BankingApprover"

        first = backend.approve(override, "first.approver@example.com")
        assert first.status_code == 202 and first.json()["outcome"] == "ApprovalRecorded"
        assert (first.json()["approvalsReceived"], first.json()["approvalsRequired"]) == (1, 2)
        assert permit.get_status(override.action_request_id or "").outcome is Outcome.PENDING_APPROVAL

        again = backend.approve(override, "first.approver@example.com")
        assert again.status_code == 409 and again.json()["outcome"] == "AlreadyApprovedByYou"

        assert backend.reject(override, "second.approver@example.com").json()["outcome"] == "Rejected"
        assert permit.wait_for_outcome(override, timeout=20, poll_interval=0.2).outcome is Outcome.REJECTED

        # The refund rules are the seeded ones, so nothing else in this suite sees a difference.
        refund = permit.request_action(
            "Refund.Issue", catalog.sample_parameters("Refund.Issue"), idempotency_key=key("sample-refund")
        )
        assert refund.outcome is Outcome.EXECUTED

    # The policy that was active before is active again.
    assert backend.active_policy()["ruleCount"] != len(sample["rules"])
    restored = backend.client(backend.new_agent()).request_action(
        "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key=key("sample-restored")
    )
    assert restored.outcome is Outcome.DENIED and restored.reason_code == "POLICY_DENY"


def test_an_allowed_action_with_no_connected_system_never_counts_as_done(backend: Backend) -> None:
    """A gateway runs an allowed action through the system connected for its target.

    A fresh gateway has nothing connected behind the catalogue's targets. Whatever it answers
    then, the action has not run and the SDK must not say it has. Today the answer is a server
    error with the request left where it was ("Current limits" in docs/PRO-CODE.md); the
    warning below puts that in the test output for as long as it stays true.
    """
    if not backend.is_real:
        pytest.skip("the test double has no target systems, so none can be left unconnected")
    action = catalog.definition("LeaveRequest.Approve")  # LOW consequence: the sample policy allows it
    targets = backend.http.get("/api/admin/targets")
    assert targets.status_code == 200, targets.text
    connected = {str(target.get("targetSystemCode", "")).upper() for target in targets.json() if target.get("enabled")}
    if action["targetSystem"].upper() in connected:
        pytest.skip(f"this gateway has a system connected for {action['targetSystem']}")

    parameters = catalog.sample_parameters(action)
    idempotency_key = key("unconnected")
    with backend.policy(catalog.sample_policy()):
        agent = backend.new_agent()
        try:
            single_attempt = backend.client(agent, retry=RetryPolicy(max_attempts=1))
            first = single_attempt.request_action(action["actionId"], parameters, idempotency_key=idempotency_key)
            assert first.outcome is not Outcome.EXECUTED, first.describe()
            answer = f"{first.outcome.value} ({first.status}, {first.reason_code})"
        except GatewayError as error:
            answer = f"HTTP {error.status_code} {error.code}"

        # The default client retries with the same key: it gets the request's state back, or the error again.
        try:
            again = backend.client(agent).request_action(
                action["actionId"], parameters, idempotency_key=idempotency_key
            )
            assert again.outcome is not Outcome.EXECUTED, again.describe()
            state = f"{again.outcome.value} ({again.status}, replayed={again.replayed})"
        except GatewayError as error:
            state = f"HTTP {error.status_code} {error.code}"

    if answer.startswith("HTTP 5"):
        warnings.warn(
            f"An allowed action with no connected system answered {answer}. Asked again with the same key: {state}.",
            stacklevel=1,
        )
