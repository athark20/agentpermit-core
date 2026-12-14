"""AgentPermit from Python in one file: allow, approval, deny.

Run it with nothing installed but the SDK - it starts the bundled test double:

    pip install agentpermit
    python quickstart.py

Or point it at a real gateway (for example ``docker compose up`` in the repository):

    AGENTPERMIT_URL=http://localhost:8080 AGENTPERMIT_ADMIN_KEY=dev-admin-key python quickstart.py

Against a real gateway the approval step waits for a person to decide in the console.
"""

from __future__ import annotations

import os
import uuid

import httpx

from agentpermit import ActionDenied, AgentPermitClient, ApprovalPending, derive_idempotency_key
from agentpermit.testing import FakeGateway
from agentpermit.testing.server import serve

AGENT_ID = "demo-agent"


def refund(amount: float, reason: str) -> dict[str, object]:
    return {"customerId": "CUST-1", "amount": amount, "currency": "AED", "reason": reason}


def register_agent(url: str) -> None:
    """Agents must be known to the gateway before they can act (an administrator's job)."""
    admin_key = os.environ.get("AGENTPERMIT_ADMIN_KEY", "")
    httpx.put(
        f"{url}/api/admin/agents/{AGENT_ID}",
        headers={"X-Admin-Key": admin_key} if admin_key else {},
        json={"agentId": AGENT_ID, "displayName": "Demo Agent", "enabled": True, "type": "Autonomous"},
    ).raise_for_status()


def run(url: str, double: FakeGateway | None) -> None:
    # One run of this script is one "order". Keys are derived from it, so running the same order
    # again would replay these requests instead of refunding the customer twice.
    order = os.environ.get("ORDER_ID") or f"order-{uuid.uuid4().hex[:8]}"

    with AgentPermitClient(url, agent_id=AGENT_ID) as permit:
        # 1. A small refund: policy allows it, the gateway executes it and returns a receipt.
        small = permit.request_action(
            "Refund.Issue",
            refund(100, "Damaged item"),
            idempotency_key=derive_idempotency_key(order, "refund", "small"),
        )
        print("1.", small.describe())
        print("   receipt", small.receipt_number, "| payload hash verified:", small.payload_hash_verified)

        # 2. A refund over the limit: policy refuses. That is an answer, not an error, and it is final.
        try:
            permit.execute(
                "Refund.Issue",
                refund(9000, "Fraud claim"),
                idempotency_key=derive_idempotency_key(order, "refund", "large"),
            )
        except ActionDenied as denied:
            print("2.", denied)
            print("   reason code:", denied.reason_code)

        # 3. A mid-sized refund: policy wants a person to sign off. Nothing has run yet.
        pending = permit.request_action(
            "Refund.Issue",
            refund(750, "Late delivery"),
            idempotency_key=derive_idempotency_key(order, "refund", "medium"),
        )
        print("3.", pending.describe())

        if double is not None:
            # With the test double we play the approver. On a real gateway a signed-in person does this
            # in the console or from the Teams notification; the agent can never do it for them.
            double.approve(pending, approver="approver@example.com")
            print("   (an approver signed off)")

        final = permit.wait_for_outcome(pending, timeout=60, poll_interval=1)
        try:
            final.raise_for_outcome()
            print("  ", final.describe(), "| receipt", final.receipt_number)
        except ApprovalPending:
            print("   still waiting for an approver; check again later with request id", final.action_request_id)


def main() -> None:
    url = os.environ.get("AGENTPERMIT_URL")
    if url:
        register_agent(url)
        run(url.rstrip("/"), None)
        return
    double = FakeGateway(agents=[AGENT_ID])
    with serve(double) as running:
        print(f"(no AGENTPERMIT_URL set: using the bundled test double at {running.url})\n")
        run(running.url, double)


if __name__ == "__main__":
    main()
