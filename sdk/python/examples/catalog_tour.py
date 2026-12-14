"""Every domain in one run: the gateway's action catalogue, against the bundled test double.

    pip install agentpermit
    python catalog_tour.py                       # all 14 domains
    python catalog_tour.py Banking Healthcare    # only these

What to look at:

* The gateway ships with ready-made actions for banking, healthcare, HR, finance and ten
  more domains. Each one carries a consequence tier: LOW, MEDIUM, HIGH or CRITICAL.
* A fresh gateway has rules for refunds only, so it would deny everything else. This
  tour loads ``catalog.sample_policy()``, which gives every action a rule from its tier:
  LOW and MEDIUM run, HIGH waits for one approver, CRITICAL waits for two different ones.
  It is a sample to try things with. Real rules are for the organisation to write.
* The agent asks the same way in every domain: an action id, its parameters and an
  idempotency key. What comes back is always one of: ran, waiting for people, or refused.

The test double runs an allowed action the way the gateway's sandbox does: recorded
and receipted, nothing real called. On a real gateway an action runs once the system
behind it is connected.
"""

from __future__ import annotations

import sys
from collections import Counter

from agentpermit import ActionResult, Outcome
from agentpermit.testing import FakeGateway, catalog

AGENT_ID = "tour-agent"


def approvers_needed(gateway: FakeGateway, result: ActionResult) -> int:
    """What an approver's console shows for a waiting request."""
    for waiting in gateway.pending_approvals():
        if waiting["approvalRequestId"] == result.approval_request_id:
            return int(waiting["requiredApprovals"])
    return 0


def tour(domains: list[str]) -> None:
    gateway = FakeGateway(agents=[AGENT_ID], policy=catalog.sample_policy())
    tally: Counter[str] = Counter()
    waiting_for_one: list[ActionResult] = []
    waiting_for_two: list[ActionResult] = []

    with gateway.client(AGENT_ID) as permit:
        for domain in domains:
            actions = catalog.definitions(domain=domain)
            print(f"\n{domain} ({len(actions)} actions)")
            for action in actions:
                action_id = action["actionId"]
                result = permit.request_action(
                    action_id, catalog.sample_parameters(action), idempotency_key=f"tour-{action_id}"
                )
                tier = catalog.consequence_tier(action)
                if result.outcome is Outcome.EXECUTED:
                    outcome = "ran"
                    # A HIGH or CRITICAL action that ran did so under a rule about amounts: say which.
                    note = f"ran: {result.reason}" if tier in ("HIGH", "CRITICAL") else "ran"
                elif result.outcome is Outcome.PENDING_APPROVAL and approvers_needed(gateway, result) > 1:
                    outcome = note = "waiting for two approvers"
                    waiting_for_two.append(result)
                elif result.outcome is Outcome.PENDING_APPROVAL:
                    outcome = note = "waiting for one approver"
                    waiting_for_one.append(result)
                else:
                    outcome = "refused"
                    note = f"refused ({result.reason_code})"
                tally[outcome] += 1
                print(f"  {action_id:<30} {tier:<9} {note}")

        print("\nSo far:", ", ".join(f"{count} {outcome}" for outcome, count in sorted(tally.items())))
        print(f"Actions that have actually run: {len(gateway.executions)}")

        # What happens next is up to people. The test double lets this script play them; on a real
        # gateway they sign in to the console or answer in Teams, and the agent can never do it for them.
        if waiting_for_one:
            request = waiting_for_one[0]
            print(f"\n{request.action_id}: one approver signs off")
            gateway.approve(request, approver="team.lead@example.com")
            done = permit.wait_for_outcome(request, timeout=10, poll_interval=0.1)
            print(f"  {done.describe()} | receipt {done.receipt_number}")

        if waiting_for_two:
            request = waiting_for_two[0]
            print(f"\n{request.action_id}: two different approvers are needed")
            first = gateway.approve(request, approver="first.approver@example.com")
            print(f"  first approver:  {first['message']}")
            print(f"  the agent sees:  {permit.get_status(request.action_request_id or '').describe()}")
            again = gateway.approve(request, approver="first.approver@example.com")
            print(f"  same person again: {again['message']}")
            second = gateway.approve(request, approver="second.approver@example.com")
            print(f"  second approver: {second['message']}")
            done = permit.wait_for_outcome(request, timeout=10, poll_interval=0.1)
            print(f"  {done.describe()} | receipt {done.receipt_number}")

        if len(waiting_for_two) > 1:
            request = waiting_for_two[1]
            print(f"\n{request.action_id}: an approver says no")
            gateway.reject(request, approver="first.approver@example.com", comment="Not without the case file")
            print(f"  {permit.wait_for_outcome(request, timeout=10, poll_interval=0.1).describe()}")

    print(f"\nActions that actually ran: {len(gateway.executions)}")
    print(f"Still waiting for people: {len(gateway.pending_approvals())}")
    print(f"Receipts in the evidence chain: {len(gateway.receipts)}")


def main(argv: list[str] | None = None) -> None:
    chosen = list(sys.argv[1:] if argv is None else argv)
    known = catalog.domains()
    if not chosen:
        print(f"{sum(known.values())} actions across {len(known)} domains, with the sample policy.")
    try:
        # Spelled the catalogue's way, whatever was typed ("banking", "customer service").
        domains = [catalog.definitions(domain=name)[0]["domain"] for name in chosen] or list(known)
    except ValueError as unknown:
        raise SystemExit(str(unknown)) from None
    tour(list(dict.fromkeys(domains)))


if __name__ == "__main__":
    main()
