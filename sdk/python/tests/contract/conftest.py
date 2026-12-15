"""One set of contract tests, two gateways.

By default the tests run against the in-memory test double. With
``AGENTPERMIT_TEST_GATEWAY_URL`` set they run, unchanged, against a real gateway::

    # the gateway, standalone (in-memory storage, nothing external, admin API open)
    ASPNETCORE_URLS=http://127.0.0.1:8080 ASPNETCORE_ENVIRONMENT=Development \\
    Persistence__Provider=InMemory Security__EnforceIdentityBinding=false \\
    Simulator__BaseUrl=http://127.0.0.1:8080 Simulator__ExecutionKey=local-execution-key \\
      dotnet run -c Release --no-launch-profile --project backend/src/AgentPermit.Gateway

    AGENTPERMIT_TEST_GATEWAY_URL=http://127.0.0.1:8080 pytest tests/contract

That is what keeps the test double honest: where it and the gateway disagree, these
tests fail on one side or the other. The real run needs a throwaway, standalone
gateway - the tests register agents, issue refunds against the built-in simulator and
deliberately get one agent quarantined. Never point it at a shared environment.

If the gateway has an admin key, pass it as ``AGENTPERMIT_TEST_ADMIN_KEY``; approvals
then also need ``Teams__AllowWorkflowDecisions=true`` on the gateway, because the
shared key alone may not decide them.

A few tests replace the gateway's active policy for their duration and put it back
afterwards; one of them also disconnects a target system and reconnects it. Against a
real gateway they are skipped unless ``AGENTPERMIT_TEST_ALLOW_POLICY_PUBLISH=1`` says the
gateway is one whose rules and connected systems may be changed. CI sets it for the
gateway it builds and throws away.

One test runs every catalogue action to the end. It does that only where each target
system is connected to the gateway's sandbox (how a fresh gateway starts), and is skipped
on a gateway that has a real system connected.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from agentpermit import ActionResult, AgentPermitClient, AsyncAgentPermitClient
from agentpermit.testing import FakeGateway

GATEWAY_URL = os.environ.get("AGENTPERMIT_TEST_GATEWAY_URL", "").strip().rstrip("/")
ADMIN_KEY = os.environ.get("AGENTPERMIT_TEST_ADMIN_KEY", "").strip()
ALLOW_POLICY_PUBLISH = os.environ.get("AGENTPERMIT_TEST_ALLOW_POLICY_PUBLISH", "").strip() == "1"


@dataclass
class Backend:
    """A gateway under test, reached only over HTTP - the same way for both kinds."""

    name: str
    base_url: str
    transport: httpx.MockTransport | None
    http: httpx.Client
    clients: list[AgentPermitClient] = field(default_factory=list)

    @property
    def is_real(self) -> bool:
        return self.name == "real"

    def new_agent(self, prefix: str = "contract") -> str:
        """Register a fresh agent, so one test's denials never count against another's."""
        agent_id = f"{prefix}-{uuid.uuid4().hex[:12]}"
        response = self.http.put(
            f"/api/admin/agents/{agent_id}",
            json={
                "agentId": agent_id,
                "displayName": f"SDK contract test {agent_id}",
                "enabled": True,
                "type": "Autonomous",
                "riskTier": "Low",
            },
        )
        assert response.status_code == 200, response.text
        return agent_id

    def client(self, agent_id: str, **kwargs: Any) -> AgentPermitClient:
        client = AgentPermitClient(self.base_url, agent_id=agent_id, transport=self.transport, **kwargs)
        self.clients.append(client)
        return client

    def async_client(self, agent_id: str, **kwargs: Any) -> AsyncAgentPermitClient:
        return AsyncAgentPermitClient(self.base_url, agent_id=agent_id, transport=self.transport, **kwargs)

    def decide(self, result: ActionResult, verb: str, approver: str = "approver@example.com") -> httpx.Response:
        """Approve or reject, as the console does on an approver's behalf."""
        assert result.approval_request_id, "this result has no approval to decide"
        return self.http.post(
            f"/api/approvals/{result.approval_request_id}/{verb}",
            json={"approverId": approver, "comment": "SDK contract test"},
        )

    def approve(self, result: ActionResult, approver: str = "approver@example.com") -> httpx.Response:
        return self.decide(result, "approve", approver)

    def reject(self, result: ActionResult, approver: str = "approver@example.com") -> httpx.Response:
        return self.decide(result, "reject", approver)

    def active_policy(self) -> dict[str, Any]:
        response = self.http.get("/api/policies/active")
        assert response.status_code == 200, response.text
        active: dict[str, Any] = response.json()
        return active

    @contextmanager
    def policy(self, snapshot: Mapping[str, Any]) -> Iterator[None]:
        """Make ``snapshot`` the active policy for the duration, then put back what was active."""
        if self.is_real and not ALLOW_POLICY_PUBLISH:
            pytest.skip(
                "this test replaces the gateway's active policy; set AGENTPERMIT_TEST_ALLOW_POLICY_PUBLISH=1 "
                "when the gateway is a throwaway one"
            )
        before = self.active_policy()
        published = self.http.post("/api/policies/publish", json=dict(snapshot))
        assert published.status_code == 200, published.text
        try:
            yield
        finally:
            # "active" reports every field of every rule, so publishing it back restores the rules.
            restore = {name: before[name] for name in ("policyCode", "version", "defaultDecision", "rules")}
            restore.update({name: before[name] for name in ("effectiveFrom", "effectiveTo") if before.get(name)})
            restored = self.http.post("/api/policies/publish", json=restore)
            assert restored.status_code == 200, restored.text

    def targets(self) -> dict[str, dict[str, Any]]:
        """The systems connected on a real gateway, by target system code in upper case."""
        assert self.is_real, "the test double has no list of connected systems"
        response = self.http.get("/api/admin/targets")
        assert response.status_code == 200, response.text
        return {str(item.get("targetSystemCode", "")).upper(): item for item in response.json()}

    @contextmanager
    def disconnected(self, target_system: str) -> Iterator[dict[str, Any] | None]:
        """Leave ``target_system`` with nothing connected for the duration, then reconnect it.

        Yields the connection that was taken away, or None when there was none. Only a real
        gateway has connections to take away: the test double keeps every target on its sandbox.
        """
        assert self.is_real, "the test double keeps every target on its sandbox"
        if not ALLOW_POLICY_PUBLISH:
            pytest.skip(
                "this test disconnects a target system; set AGENTPERMIT_TEST_ALLOW_POLICY_PUBLISH=1 "
                "when the gateway is a throwaway one"
            )
        before = self.targets().get(target_system.upper())
        if before is not None:
            removed = self.http.delete(f"/api/admin/targets/{target_system}")
            assert removed.status_code == 204, removed.text
        try:
            yield before
        finally:
            if before is not None:
                # A connection saved with no consequence class gets one from the gateway's classifier.
                # LOW is the mildest, so it leaves each action's own class in force, as having none did.
                restore = {**before, "consequenceTier": before.get("consequenceTier") or "LOW"}
                restored = self.http.put(f"/api/admin/targets/{target_system}", json=restore)
                assert restored.status_code == 200, restored.text

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.http.close()


@pytest.fixture
def backend() -> Iterator[Backend]:
    if GATEWAY_URL:
        headers = {"X-Admin-Key": ADMIN_KEY} if ADMIN_KEY else {}
        target = Backend("real", GATEWAY_URL, None, httpx.Client(base_url=GATEWAY_URL, headers=headers, timeout=30))
    else:
        fake = FakeGateway()
        target = Backend(
            "fake", fake.base_url, fake.transport(), httpx.Client(base_url=fake.base_url, transport=fake.transport())
        )
    yield target
    target.close()


def refund(amount: Any = 100, **overrides: Any) -> dict[str, Any]:
    parameters = {"customerId": "CUST-1001", "amount": amount, "currency": "AED", "reason": "Service failure"}
    parameters.update(overrides)
    return parameters


def key(label: str) -> str:
    """A fresh idempotency key: the real gateway keeps state between test runs."""
    return f"contract-{label}-{uuid.uuid4().hex}"
