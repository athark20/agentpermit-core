"""The asyncio client: the same behaviour as the blocking one."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from agentpermit import (
    ActionDenied,
    ApprovalPending,
    AsyncAgentPermitClient,
    ConfigurationError,
    IdempotencyKeyConflict,
    Outcome,
    TransportError,
)
from agentpermit.testing import FakeGateway, catalog

from conftest import AGENT, refund


@pytest.fixture
async def apermit(gateway: FakeGateway) -> Any:
    client = gateway.async_client(AGENT)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        hook = getattr(client, "on_sleep", None)
        if hook is not None:
            hook(seconds)

    client._sleep = fake_sleep
    client.slept = slept  # type: ignore[attr-defined]
    yield client
    await client.aclose()


async def test_the_three_decisions(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    allowed = await apermit.request_action("Refund.Issue", refund(100), idempotency_key="async-key-1")
    pending = await apermit.request_action("Refund.Issue", refund(750), idempotency_key="async-key-2")
    denied = await apermit.request_action("Refund.Issue", refund(9000), idempotency_key="async-key-3")

    assert allowed.executed and allowed.payload_hash_verified is True
    assert pending.pending_approval and denied.reason_code == "POLICY_DENY"
    assert len(gateway.executions) == 1


async def test_wait_and_status(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    pending = await apermit.request_action("Refund.Issue", refund(750), idempotency_key="async-key-4")
    apermit.on_sleep = lambda seconds: gateway.approve(pending)  # type: ignore[attr-defined]

    final = await apermit.wait_for_outcome(pending, timeout=30, poll_interval=1)
    assert final.executed and final.approval_request_id == pending.approval_request_id
    assert (await apermit.get_status(pending.action_request_id or "")).executed
    assert (await apermit.wait_for_outcome(pending.action_request_id or "")).executed


async def test_execute(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    assert (await apermit.execute("Refund.Issue", refund(100), idempotency_key="async-key-5")).executed
    with pytest.raises(ActionDenied):
        await apermit.execute("Refund.Issue", refund(9000), idempotency_key="async-key-6")
    with pytest.raises(ApprovalPending):
        await apermit.execute("Refund.Issue", refund(750), idempotency_key="async-key-7", wait_timeout=0)


async def test_retries_reuse_the_request(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    gateway.fail_next(1, status=503)
    gateway.fail_next(1, exception=httpx.ReadTimeout("lost"), after_processing=True)
    result = await apermit.request_action("Refund.Issue", refund(100), idempotency_key="async-key-8")

    assert result.executed and result.replayed and len(gateway.executions) == 1
    calls = [c for c in gateway.calls if c.path == "/api/actions/request"]
    assert len(calls) == 3 and calls[0].body == calls[1].body == calls[2].body
    assert len(apermit.slept) == 2  # type: ignore[attr-defined]


async def test_transport_failure_is_not_permission(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    gateway.fail_next(3, exception=httpx.ConnectError("down"))
    with pytest.raises(TransportError):
        await apermit.request_action("Refund.Issue", refund(100), idempotency_key="async-key-9")
    assert gateway.executions == []


async def test_key_conflict_and_misuse(gateway: FakeGateway, apermit: AsyncAgentPermitClient) -> None:
    gateway.register_action({"actionId": "Order.Lookup", "requestSchema": {"type": "object"}})
    gateway.register_action({"actionId": "Order.Cancel", "requestSchema": {"type": "object"}})
    gateway.set_policy({"policyCode": "P", "version": "1", "defaultDecision": "ALLOW", "rules": []})
    await apermit.request_action("Order.Lookup", {"orderId": "1"}, idempotency_key="async-key-10")
    with pytest.raises(IdempotencyKeyConflict):
        await apermit.request_action("Order.Cancel", {"orderId": "1"}, idempotency_key="async-key-10")
    with pytest.raises(ConfigurationError):
        await apermit.request_action("Refund.Issue", refund(), idempotency_key="short")


async def test_sync_and_async_token_providers() -> None:
    gateway = FakeGateway(agents=[AGENT], tokens={"good-token": AGENT})

    async def async_provider() -> str:
        return "good-token"

    for token in ("good-token", lambda: "good-token", async_provider):
        async with gateway.async_client(AGENT, token=token) as permit:
            result = await permit.request_action("Refund.Issue", refund(), idempotency_key="async-token-1")
            assert result.outcome is Outcome.EXECUTED
    async with gateway.async_client(AGENT, token=lambda: "") as permit:
        with pytest.raises(ConfigurationError):
            await permit.request_action("Refund.Issue", refund(), idempotency_key="async-token-2")


async def test_list_actions(apermit: AsyncAgentPermitClient) -> None:
    assert {a.action_id for a in await apermit.list_actions()} == set(catalog.action_ids())
    with pytest.raises(LookupError):
        await apermit.list_actions(only=["Nope.Action"])


async def test_supplied_async_http_client_is_not_closed(gateway: FakeGateway) -> None:
    http = httpx.AsyncClient(transport=gateway.transport())
    async with AsyncAgentPermitClient(gateway.base_url, agent_id=AGENT, http_client=http) as permit:
        assert (await permit.request_action("Refund.Issue", refund(), idempotency_key="async-key-11")).executed
    assert not http.is_closed
    await http.aclose()
    with pytest.raises(ConfigurationError):
        AsyncAgentPermitClient(
            "http://x", agent_id=AGENT, http_client=httpx.AsyncClient(), transport=gateway.transport()
        )
