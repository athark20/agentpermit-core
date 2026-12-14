"""Test utilities: an in-memory gateway to run an agent against.

:class:`FakeGateway` is a **test double**, not an enforcement point. It mirrors the
real gateway's wire contract so governance paths (allow, approval, denial, replay,
quarantine) can be unit-tested and the examples run with no infrastructure::

    from agentpermit.testing import FakeGateway

    gateway = FakeGateway(agents=["refund-agent"])
    permit = gateway.client("refund-agent")

It starts with the gateway's whole action catalogue registered: banking, healthcare,
HR, finance and ten more domains. :mod:`agentpermit.testing.catalog` lists them, makes
parameters that fit each action, and has a sample policy with a rule for every one::

    from agentpermit.testing import FakeGateway, catalog

    gateway = FakeGateway(agents=["bank-agent"], policy=catalog.sample_policy())

To run it as a local HTTP server instead::

    python -m agentpermit.testing.server --port 8080 --agent demo-agent
"""

from . import catalog
from .fake_gateway import BASELINE_POLICY, REFUND_ACTION, Execution, FakeGateway, RecordedCall, TargetFailure

__all__ = ["FakeGateway", "Execution", "TargetFailure", "RecordedCall", "REFUND_ACTION", "BASELINE_POLICY", "catalog"]
