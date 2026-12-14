"""Shared fixtures: an in-memory gateway and clients that never really sleep."""

from __future__ import annotations

from typing import Any

import pytest

from agentpermit import AgentPermitClient
from agentpermit.testing import FakeGateway

AGENT = "refund-agent"


def refund(amount: Any = 100, **overrides: Any) -> dict[str, Any]:
    """Parameters for the baseline Refund.Issue action."""
    parameters = {"customerId": "CUST-1", "amount": amount, "currency": "AED", "reason": "Damaged item"}
    parameters.update(overrides)
    return parameters


class Sleeps(list):  # type: ignore[type-arg]
    """Records requested sleeps instead of sleeping; optional hook runs on each one."""

    hook: Any = None

    def __call__(self, seconds: float) -> None:
        self.append(seconds)
        if self.hook is not None:
            self.hook(seconds)


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway(agents=[AGENT])


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


@pytest.fixture
def permit(gateway: FakeGateway, sleeps: Sleeps) -> Any:
    client = gateway.client(AGENT)
    client._sleep = sleeps
    yield client
    client.close()


def no_sleep(client: AgentPermitClient) -> AgentPermitClient:
    client._sleep = lambda seconds: None
    return client
