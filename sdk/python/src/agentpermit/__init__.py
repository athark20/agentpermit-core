"""AgentPermit SDK for Python.

AgentPermit is an enforcement and evidence gateway for AI agents: before an agent does
something real it asks the gateway, which answers ALLOW, REQUIRE_APPROVAL or DENY and
records a signed receipt. This package is the pro-code way in - for agents written in
Python rather than built in Copilot Studio.

Quick start::

    from agentpermit import AgentPermitClient, derive_idempotency_key

    with AgentPermitClient("http://localhost:8080", agent_id="demo-agent") as permit:
        result = permit.request_action(
            "Refund.Issue",
            {"customerId": "CUST-1", "amount": 100, "currency": "AED", "reason": "Damaged item"},
            idempotency_key=derive_idempotency_key("order-8841", "refund"),
        )
        print(result.outcome, result.describe())

See ``agentpermit.integrations.langchain`` for LangChain and LangGraph tools and
``agentpermit.testing`` for an in-memory gateway to test an agent against.
"""

from ._core import RetryPolicy
from ._version import __version__
from .auth import azure_identity_async_token_provider, azure_identity_token_provider
from .canonical import payload_hash
from .catalog import ActionSpec, tool_name_for
from .client import AgentPermitClient, AsyncAgentPermitClient
from .errors import (
    ActionCancelled,
    ActionDenied,
    ActionNotExecuted,
    AgentPermitError,
    ApprovalExpired,
    ApprovalPending,
    ApprovalRejected,
    AuthenticationError,
    ConfigurationError,
    ExecutionFailed,
    ExecutionInProgress,
    GatewayBusy,
    GatewayError,
    IdempotencyKeyConflict,
    NotFoundError,
    ProtocolError,
    RequestRejected,
    TransportError,
)
from .idempotency import derive_idempotency_key, new_idempotency_key
from .models import ActionResult, Decision, Outcome, Receipt

__all__ = [
    "__version__",
    "AgentPermitClient",
    "AsyncAgentPermitClient",
    "RetryPolicy",
    "ActionResult",
    "ActionSpec",
    "Decision",
    "Outcome",
    "Receipt",
    "derive_idempotency_key",
    "new_idempotency_key",
    "payload_hash",
    "tool_name_for",
    "azure_identity_token_provider",
    "azure_identity_async_token_provider",
    "AgentPermitError",
    "ConfigurationError",
    "TransportError",
    "GatewayError",
    "RequestRejected",
    "AuthenticationError",
    "NotFoundError",
    "GatewayBusy",
    "ProtocolError",
    "IdempotencyKeyConflict",
    "ActionNotExecuted",
    "ActionDenied",
    "ApprovalRejected",
    "ApprovalExpired",
    "ApprovalPending",
    "ExecutionInProgress",
    "ActionCancelled",
    "ExecutionFailed",
]
