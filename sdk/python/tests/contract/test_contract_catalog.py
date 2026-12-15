"""Every domain: what the gateway does with its whole action catalogue.

The test double ships a copy of the catalogue and claims to treat it as the gateway
does. These tests hold both to that, action by action: what is registered, what each
action accepts, what is decided with and without a rule, and that every action then runs
to the end. A fresh gateway connects each target system the catalogue names to its
sandbox, and the test double does the same, so running an action here calls no real
system.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agentpermit import AgentPermitClient, Decision, Outcome, RetryPolicy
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


def _see_it_through(backend: Backend, permit: AgentPermitClient, item: Mapping[str, Any]) -> str | None:
    """Ask for one action and take it to the end. Says what went wrong, or None when it ran."""
    result = permit.request_action(item["actionId"], catalog.sample_parameters(item), idempotency_key=key("end-to-end"))
    simulated_refund = item["targetSystem"] == "REFUND_SIMULATOR"

    if result.outcome is Outcome.EXECUTED and not simulated_refund:
        # The response that carried the execution carries the sandbox's result document.
        document = result.result if isinstance(result.result, dict) else {}
        said = (document.get("sandbox"), document.get("actionId"), document.get("targetSystem"))
        if said != (True, item["actionId"], item["targetSystem"]):
            return f"the result is not the sandbox's: {result.result!r}"
        if document.get("resourceId") != result.target_resource_id:
            return f"the result names {document.get('resourceId')!r}, the answer {result.target_resource_id!r}"
        if "no real downstream system was called" not in str(document.get("note", "")).lower():
            return f"the result does not say that nothing real was called: {document.get('note')!r}"

    if result.outcome is Outcome.PENDING_APPROVAL:
        waiting = backend.http.get(f"/api/approvals/{result.approval_request_id}")
        if waiting.status_code != 200:
            return f"the approval could not be read: HTTP {waiting.status_code} {waiting.text[:200]}"
        needed = int(waiting.json()["requiredApprovals"])
        for number in range(1, needed + 1):
            decided = backend.approve(result, f"approver.{number}@example.com")
            expected = (200, "Executed") if number == needed else (202, "ApprovalRecorded")
            answered = decided.json().get("outcome") if decided.status_code in (200, 202) else None
            if (decided.status_code, answered) != expected:
                return f"approval {number} of {needed} answered HTTP {decided.status_code} {decided.text[:200]}"
        result = permit.get_status(result.action_request_id or "")

    if result.outcome is not Outcome.EXECUTED:
        return result.describe()
    receipt = result.receipt
    if receipt is None or receipt.kind != "EXECUTION" or receipt.execution_status != "Succeeded":
        return f"no execution receipt: {receipt!r}"
    prefix = "RF-" if simulated_refund else "SBX-"
    if not (receipt.target_resource_id or "").startswith(prefix):
        return f"expected a {prefix} resource id, got {receipt.target_resource_id!r}"
    return None


def test_every_catalogue_action_runs_end_to_end(backend: Backend) -> None:
    """With a rule in place, each action runs: asked, approved where the rule wants people, executed, receipted.

    Nothing real is called. A fresh gateway connects every target system the catalogue names to
    its sandbox and refunds to the refund simulator; the test double does the same. A gateway
    that has a real system connected is left alone.
    """
    if backend.is_real:
        connected = backend.targets()
        adapters = {}
        for code in sorted({item["targetSystem"].upper() for item in ALL}):
            entry = connected.get(code) or {}
            adapters[code] = str(entry.get("adapterType") or "").upper() if entry.get("enabled") else ""
        real = {
            code: adapter for code, adapter in adapters.items() if adapter not in ("", "SANDBOX", "REFUND_SIMULATOR")
        }
        if real:
            pytest.skip(f"this gateway has real systems connected ({real}); the actions are not run against them")
        missing = [code for code, adapter in adapters.items() if not adapter]
        assert not missing, f"nothing is connected for {missing}: a fresh gateway connects each one to its sandbox"

    problems: dict[str, str] = {}
    ran = 0
    with backend.policy(catalog.sample_policy()):
        for domain in catalog.domains():
            # A fresh agent per domain keeps every agent far below the per-agent execution limit.
            permit = backend.client(backend.new_agent())
            for item in catalog.definitions(domain=domain):
                problem = _see_it_through(backend, permit, item)
                if problem is None:
                    ran += 1
                else:
                    problems[item["actionId"]] = problem
    assert not problems
    assert ran == len(ALL)


def test_an_allowed_action_with_no_connected_system_fails_cleanly(backend: Backend) -> None:
    """Allowed by the rules, but nothing is connected for the action's target system.

    The gateway says so plainly: no server error, the request finished as FAILED with
    ``TARGET_NOT_CONNECTED``, nothing executed, and the same answer for whoever asks again.
    """
    if not backend.is_real:
        pytest.skip("the test double keeps every target on its sandbox, so none can be left unconnected")
    action = catalog.definition("LeaveRequest.Approve")  # LOW consequence: the sample policy allows it
    target_system = action["targetSystem"]
    parameters = catalog.sample_parameters(action)
    idempotency_key = key("unconnected")

    with backend.policy(catalog.sample_policy()):
        with backend.disconnected(target_system) as connection:
            agent = backend.new_agent()
            # A single attempt: a server error would surface here, not be retried away.
            permit = backend.client(agent, retry=RetryPolicy(max_attempts=1))
            first = permit.request_action(action["actionId"], parameters, idempotency_key=idempotency_key)
            assert first.decision is Decision.ALLOW and first.status == "FAILED", first.describe()
            assert first.outcome is Outcome.FAILED and first.reason_code == "TARGET_NOT_CONNECTED"
            assert target_system in (first.reason or "") and "Nothing was executed" in (first.reason or "")
            assert first.receipt is None and first.target_resource_id is None and first.result is None

            # The request is finished, not left waiting: a status read and a second ask both say so.
            assert permit.get_status(first.action_request_id or "").outcome is Outcome.FAILED
            again = backend.client(agent).request_action(
                action["actionId"], parameters, idempotency_key=idempotency_key
            )
            assert again.replayed and again.outcome is Outcome.FAILED

        # Connected again, as it was.
        if connection is not None:
            again_connected = backend.targets()[target_system.upper()]
            assert again_connected["enabled"] is True
            assert again_connected["adapterType"] == connection["adapterType"]
