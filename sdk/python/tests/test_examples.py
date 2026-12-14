"""The examples are documentation that runs: keep them running."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # type hints in the example are resolved through sys.modules
    spec.loader.exec_module(module)
    return module


def test_quickstart(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTPERMIT_URL", raising=False)
    load("quickstart").main()
    out = capsys.readouterr().out
    assert "1. Refund.Issue was executed (RF-000001)." in out and "payload hash verified: True" in out
    assert "2. Refund.Issue was denied [POLICY_DENY]" in out
    assert "3. Refund.Issue is waiting for human approval" in out
    assert "Refund.Issue was executed (RF-000002)." in out


def test_langgraph_refund_agent(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("langgraph")
    load("langgraph_refund_agent").main()
    out = capsys.readouterr().out
    assert "agent: Done. Your refund reference is RF-000001." in out
    assert "[paused] Refund.Issue of 750 needs a human approver" in out
    assert "refunds issued so far: 1" in out  # nothing ran while it was paused
    assert "agent: Done. Your refund reference is RF-000002." in out
    assert "agent: I can't do that: Amount exceeds the 2000 maximum; denied." in out
    assert "refunds actually issued: [100, 750]" in out


def test_catalog_tour(capsys: pytest.CaptureFixture[str]) -> None:
    from agentpermit.testing import catalog

    tour = load("catalog_tour")
    domains = catalog.domains()
    tour.main([])
    out = capsys.readouterr().out

    assert f"{sum(domains.values())} actions across {len(domains)} domains, with the sample policy." in out
    assert all(f"\n{name} ({count} actions)\n" in out for name, count in domains.items())
    assert "  LeaveRequest.Approve           LOW       ran\n" in out
    assert "  Card.Block                     HIGH      waiting for one approver\n" in out
    assert "  Prescription.Issue             CRITICAL  waiting for two approvers\n" in out
    assert "  Refund.Issue                   HIGH      ran: Matched rule 'Auto-approve small refunds'" in out
    tally = re.search(r"So far: (\d+) ran, (\d+) waiting for one approver, (\d+) waiting for two approvers", out)
    assert tally is not None and sum(map(int, tally.groups())) == sum(domains.values())
    ran = int(tally.group(1))
    assert f"Actions that have actually run: {ran}\n" in out  # nothing that waits for a person has run

    assert "first approver:  Your approval is recorded (1 of 2)." in out
    assert "same person again: You have already approved this request." in out
    assert "second approver: Approved and executed." in out
    assert "was rejected by an approver and did not run." in out
    assert f"Actions that actually ran: {ran + 2}\n" in out  # the two that people approved
    assert f"Still waiting for people: {sum(domains.values()) - ran - 3}\n" in out

    tour.main(["healthcare", "Customer Service", "Healthcare"])
    out = capsys.readouterr().out
    assert out.count("\nHealthcare (3 actions)\n") == 1 and "\nCustomerService (5 actions)\n" in out
    assert "Banking" not in out and "actions across" not in out
    with pytest.raises(SystemExit, match="unknown domain 'Insurance'"):
        tour.main(["Insurance"])
