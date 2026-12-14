"""Retries: only when no decision came back, and always the identical request."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agentpermit import AgentPermitClient, ConfigurationError, GatewayBusy, RetryPolicy, TransportError
from agentpermit._core import Poller, parse_retry_after
from agentpermit.testing import FakeGateway

from conftest import AGENT, Sleeps, refund


def request_calls(gateway: FakeGateway) -> list[Any]:
    return [c for c in gateway.calls if c.path.endswith("/api/actions/request")]


def test_a_busy_gateway_is_retried_with_the_identical_request(
    gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps
) -> None:
    gateway.fail_next(2, status=503)
    result = permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-1")

    assert result.executed and not result.replayed
    calls = request_calls(gateway)
    assert [c.status for c in calls] == [503, 503, 200]
    assert calls[0].body == calls[1].body == calls[2].body  # same key, same correlation id, same payload
    assert len(sleeps) == 2 and 0.25 <= sleeps[0] <= 0.5 and 0.5 <= sleeps[1] <= 1.0
    assert len(gateway.executions) == 1


def test_a_connection_failure_is_retried(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    gateway.fail_next(1, exception=httpx.ConnectError("connection refused"))
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-2").executed
    assert len(request_calls(gateway)) == 2 and len(sleeps) == 1


def test_a_lost_answer_does_not_run_the_action_twice(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    # The gateway executes the refund, then the response is lost on the way back. This is the case
    # the idempotency key exists for: the retry must replay, not pay again.
    gateway.fail_next(1, exception=httpx.ReadTimeout("timed out reading the response"), after_processing=True)

    result = permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-3")

    assert result.executed and result.replayed
    assert result.target_resource_id == "RF-000001"
    assert len(request_calls(gateway)) == 2 and len(gateway.executions) == 1


def test_a_lost_answer_for_a_pending_approval_is_recovered(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    gateway.fail_next(1, status=502, after_processing=True)
    result = permit.request_action("Refund.Issue", refund(750), idempotency_key="retry-key-4")
    assert result.pending_approval and result.replayed and len(gateway.pending_approvals()) == 1


def test_when_retries_run_out_the_outcome_is_unknown_not_allowed(
    gateway: FakeGateway, permit: AgentPermitClient
) -> None:
    gateway.fail_next(3, exception=httpx.ConnectError("no route to host"))
    with pytest.raises(TransportError) as caught:
        permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-5")
    assert caught.value.idempotency_key == "retry-key-5"
    assert "same idempotency key" in str(caught.value)
    assert len(request_calls(gateway)) == 3 and gateway.executions == []

    # ...and trying again later with the same key is safe.
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-5").executed
    assert len(gateway.executions) == 1


def test_persistent_503_raises_gateway_busy(gateway: FakeGateway, permit: AgentPermitClient) -> None:
    gateway.fail_next(3, status=503)
    with pytest.raises(GatewayBusy) as caught:
        permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-6")
    assert caught.value.status_code == 503 and caught.value.idempotency_key == "retry-key-6"
    assert len(request_calls(gateway)) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_client_errors_are_not_retried(
    gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps, status: int
) -> None:
    gateway.fail_next(1, status=status)
    with pytest.raises(Exception) as caught:
        permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-7")
    assert getattr(caught.value, "status_code", None) == status
    assert len(request_calls(gateway)) == 1 and sleeps == []


def test_a_decision_is_never_retried(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    for index, amount in enumerate((9000, 750, 100)):
        permit.request_action("Refund.Issue", refund(amount), idempotency_key=f"decision-key-{index}")
    assert len(request_calls(gateway)) == 3 and sleeps == []


def test_retry_after_is_honoured_and_capped(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    gateway.fail_next(1, status=429, retry_after="3")
    gateway.fail_next(1, status=429, retry_after="3600")
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-8").executed
    assert sleeps == [3.0, 8.0]  # the second is capped at RetryPolicy.backoff_max


def test_retries_can_be_turned_off(gateway: FakeGateway) -> None:
    gateway.fail_next(1, status=503)
    with gateway.client(AGENT, retry=RetryPolicy(max_attempts=1)) as permit, pytest.raises(GatewayBusy):
        permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-9")
    assert len(request_calls(gateway)) == 1


def test_status_reads_are_retried_too(gateway: FakeGateway, permit: AgentPermitClient, sleeps: Sleeps) -> None:
    created = permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-10")
    gateway.fail_next(1, status=504)
    assert permit.get_status(created.action_request_id or "").executed and len(sleeps) == 1


def test_the_retried_bytes_are_byte_identical() -> None:
    seen: list[bytes] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        if len(seen) < 3:
            return httpx.Response(500, json={"code": "UNEXPECTED"})
        return httpx.Response(
            200, json={"decision": "DENY", "status": "DENIED", "actionId": "Refund.Issue", "agentId": AGENT}
        )

    permit = AgentPermitClient("http://x", agent_id=AGENT, transport=httpx.MockTransport(flaky))
    permit._sleep = lambda seconds: None
    assert permit.request_action("Refund.Issue", refund(100), idempotency_key="retry-key-11").denied
    assert len(seen) == 3 and seen[0] == seen[1] == seen[2]
    assert json.loads(seen[0])["idempotencyKey"] == "retry-key-11"


def test_retry_policy_delays() -> None:
    policy = RetryPolicy(max_attempts=5, backoff_base=1.0, backoff_max=4.0)

    class Fixed:
        @staticmethod
        def uniform(low: float, high: float) -> float:
            return high

    assert [policy.delay(n, rng=Fixed) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 4.0]
    assert policy.delay(1, retry_after=0.5) == 0.5 and policy.delay(1, retry_after=99) == 4.0
    assert policy.should_retry(503) and not policy.should_retry(400)
    assert RetryPolicy(backoff_base=0).delay(3) == 0.0
    with pytest.raises(ConfigurationError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ConfigurationError):
        RetryPolicy(backoff_base=-1)


def test_parse_retry_after() -> None:
    assert parse_retry_after(None) is None and parse_retry_after("") is None and parse_retry_after("soon") is None
    assert parse_retry_after("7") == 7.0 and parse_retry_after(" 1.5 ") == 1.5 and parse_retry_after("-3") == 0.0
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:10 GMT", now=lambda: 1445412480.0) == 10.0
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=lambda: 1445412490.0) == 0.0


def test_poller_never_sleeps_past_the_deadline() -> None:
    now = [100.0]
    poller = Poller(timeout=10, interval=4, max_interval=5, clock=lambda: now[0])
    delays = []
    while (delay := poller.next_delay()) is not None:
        delays.append(delay)
        now[0] += delay
    assert delays == [4, 5, 1]
    with pytest.raises(ConfigurationError):
        Poller(timeout=-1)
    with pytest.raises(ConfigurationError):
        Poller(timeout=1, interval=0)
