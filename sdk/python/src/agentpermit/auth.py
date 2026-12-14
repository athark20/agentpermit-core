"""Access tokens for the gateway.

In production an agent proves who it is with a bearer token for the gateway API; the
gateway (and API Management in front of it) derives the agent from the token, never
from the request body. The clients accept the token as:

* a string - fine for a short script, wrong for anything long-lived;
* a zero-argument callable returning the current token - called once per request, so
  a provider that caches and refreshes (azure-identity, MSAL) just works. The async
  client also accepts a callable that returns an awaitable.

Locally, against ``docker compose up``, no token is needed at all.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, Union

from .errors import ConfigurationError

__all__ = ["TokenSource", "azure_identity_token_provider", "azure_identity_async_token_provider"]

TokenSource = Union[str, Callable[[], Union[str, Awaitable[str]]], None]  # noqa: UP007 - a runtime alias


def azure_identity_token_provider(credential: Any, scope: str) -> Callable[[], str]:
    """Wrap an ``azure-identity`` credential as a token provider.

    ``credential`` is any synchronous credential (``ClientSecretCredential``,
    ``ManagedIdentityCredential``, ``WorkloadIdentityCredential`` ...); ``scope`` is
    the gateway API's scope, normally ``api://<gateway-app-id>/.default``. The
    credential does its own caching and refresh::

        from azure.identity import ManagedIdentityCredential
        token = azure_identity_token_provider(ManagedIdentityCredential(), "api://<gateway-app-id>/.default")
        client = AgentPermitClient(base_url, agent_id="invoice-agent", token=token)
    """
    if not scope:
        raise ConfigurationError("scope is required, for example api://<gateway-app-id>/.default")

    def provider() -> str:
        return str(credential.get_token(scope).token)

    return provider


def azure_identity_async_token_provider(credential: Any, scope: str) -> Callable[[], Awaitable[str]]:
    """The same for an ``azure.identity.aio`` credential and the async client."""
    if not scope:
        raise ConfigurationError("scope is required, for example api://<gateway-app-id>/.default")

    async def provider() -> str:
        return str((await credential.get_token(scope)).token)

    return provider


def _checked(token: object) -> str:
    if not isinstance(token, str) or not token.strip():
        # An empty token would silently turn an authenticated call into an anonymous one.
        raise ConfigurationError("the token provider returned no token")
    return token.strip()


def resolve_token(source: TokenSource) -> str | None:
    """The current token for a synchronous client."""
    if source is None:
        return None
    if isinstance(source, str):
        return _checked(source)
    value = source()
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise ConfigurationError(
            "the token provider is asynchronous; use AsyncAgentPermitClient or pass a synchronous provider"
        )
    return _checked(value)


async def resolve_token_async(source: TokenSource) -> str | None:
    """The current token for the asynchronous client."""
    if source is None:
        return None
    if isinstance(source, str):
        return _checked(source)
    value = source()
    if inspect.isawaitable(value):
        value = await value
    return _checked(value)
