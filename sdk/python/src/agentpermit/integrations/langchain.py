"""Governed tools for LangChain and LangGraph agents.

:func:`governed_tools` turns AgentPermit actions into LangChain tools. The model sees
an ordinary tool with the action's own parameter schema; every call goes to the
gateway first, and the tool's answer tells the model what happened - executed, denied,
or waiting for a person.

What the adapter takes care of:

**Idempotency without bookkeeping.** The key for each call is derived from the
LangGraph thread id and the model's tool-call id. Both survive a checkpoint, so a
node that is re-run - after a crash, a retry, or a resume - asks the gateway about the
*same* action instead of creating a second one.

**Approvals that pause the graph.** With ``on_approval="interrupt"`` a call that needs
sign-off interrupts the graph (LangGraph's ``interrupt``). The approval itself happens
in AgentPermit - the console or Teams - by a signed-in approver. Resuming the graph
re-asks the gateway with the same key and continues with whatever was decided. The
value a caller resumes with is ignored on purpose: nothing an application passes into
the graph can approve an action; only the gateway's own record can.

**A refusal the model cannot argue with.** A denial comes back as tool output telling
the model the action did not happen and must not be retried or reworded. The gateway
quarantines an agent that keeps probing a block, so this is not a courtesy.

**Model-safe tool names.** ``Refund.Issue`` is exposed as ``Refund_Issue``; the major
function-calling APIs reject dots in tool names.

Requires ``langchain-core`` (``pip install "agentpermit[langchain]"``) and, for
``on_approval="interrupt"``, ``langgraph`` (``pip install "agentpermit[langgraph]"``).
"""

from __future__ import annotations

import enum
import json
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Union

try:
    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import InjectedToolCallId, StructuredTool
    from pydantic import ConfigDict, Field, WithJsonSchema, create_model
except ImportError as exc:  # pragma: no cover - exercised only without the extra installed
    raise ImportError(
        'agentpermit.integrations.langchain needs langchain-core and pydantic: pip install "agentpermit[langchain]"'
    ) from exc

from ..catalog import ActionSpec, tool_name_for
from ..client import AgentPermitClient, AsyncAgentPermitClient
from ..errors import ConfigurationError
from ..idempotency import derive_idempotency_key
from ..models import ActionResult, Outcome

__all__ = [
    "governed_tool",
    "governed_tools",
    "agoverned_tools",
    "action_status_tool",
    "KeyContext",
    "APPROVAL_INTERRUPT",
]

OnApproval = Literal["return", "wait", "interrupt"]
AnyClient = Union[AgentPermitClient, AsyncAgentPermitClient]  # noqa: UP007 - a runtime alias

#: ``type`` of the value a governed tool interrupts a LangGraph run with.
APPROVAL_INTERRUPT = "agentpermit.approval_required"

# One per process: keeps keys from colliding between runs when there is no thread id.
_PROCESS_NAMESPACE = uuid.uuid4().hex


class _Missing(enum.Enum):
    """The default of an optional parameter the model did not supply.

    An enum member because it must survive being used as a pydantic default: it is
    never copied, and it serialises to its value (``None``), so the tool's JSON schema
    shows the familiar ``"default": null``. Inside the tool it is recognised by
    identity, which is what separates "not supplied" from an explicit null.
    """

    ABSENT = None


_ABSENT = _Missing.ABSENT


@dataclass(frozen=True)
class KeyContext:
    """What a custom ``idempotency_key_fn`` gets to derive a key from."""

    action_id: str
    tool_call_id: str
    #: The LangGraph thread id, when the run has a checkpointer.
    thread_id: str | None
    parameters: Mapping[str, Any]
    config: Mapping[str, Any]


_GUIDANCE: dict[Outcome, str] = {
    Outcome.EXECUTED: "The action was carried out. Report the result to the user.",
    Outcome.DENIED: (
        "This action was refused and did NOT happen. Do not call the tool again for it, and do not "
        "try a different amount, wording or action to get around the refusal. Tell the user it is "
        "not permitted, and why."
    ),
    Outcome.PENDING_APPROVAL: (
        "This action needs a human approver and has NOT happened yet. It has been sent for approval. "
        "Tell the user it is awaiting sign-off. Do not call the tool again for the same request."
    ),
    Outcome.IN_PROGRESS: (
        "This action was accepted and is still being carried out. Do not call the tool again for it; "
        "tell the user it is in progress."
    ),
    Outcome.REJECTED: (
        "A human approver declined this action and it did NOT happen. Do not retry it. Tell the user it was declined."
    ),
    Outcome.EXPIRED: (
        "Nobody approved this action in time and it did NOT happen. Tell the user; a new request is "
        "needed if they still want it."
    ),
    Outcome.CANCELLED: "This action was cancelled and did NOT happen. Tell the user.",
    Outcome.FAILED: (
        "The action was permitted, but the target system could not complete it and it did NOT take "
        "effect. Tell the user it failed, and why."
    ),
    Outcome.UNKNOWN: (
        "The governance gateway's answer could not be interpreted. Treat the action as NOT done and "
        "tell the user it could not be confirmed."
    ),
}


def _content_for(result: ActionResult) -> str:
    """What the model reads: the outcome, the facts, and what to do about it."""
    body: dict[str, Any] = {"status": result.outcome.value, "action": result.action_id}
    if result.outcome is Outcome.EXECUTED:
        if result.result is not None:
            body["result"] = result.result
        if result.target_resource_id:
            body["targetResourceId"] = result.target_resource_id
        if result.receipt_number:
            body["receiptNumber"] = result.receipt_number
    else:
        if result.reason_code:
            body["reasonCode"] = result.reason_code
        if result.reason:
            body["reason"] = result.reason
        if result.action_request_id and not result.terminal:
            body["actionRequestId"] = result.action_request_id
    body["message"] = _GUIDANCE[result.outcome]
    return json.dumps(body, default=str)


def _invalid_arguments(action_id: str, problems: list[str]) -> tuple[str, dict[str, Any]]:
    content = json.dumps(
        {
            "status": "not_sent",
            "action": action_id,
            "problems": problems,
            "message": (
                "The arguments are not valid for this action, so nothing was sent. "
                "Correct them and call the tool again."
            ),
        }
    )
    return content, {"outcome": "not_sent", "actionId": action_id, "problems": problems}


def _thread_id(config: Mapping[str, Any] | None) -> str | None:
    configurable = (config or {}).get("configurable")
    thread = configurable.get("thread_id") if isinstance(configurable, Mapping) else None
    return str(thread) if thread not in (None, "") else None


def _interrupt_payload(result: ActionResult, parameters: Mapping[str, Any], tool_call_id: str) -> dict[str, Any]:
    return {
        "type": APPROVAL_INTERRUPT,
        "actionId": result.action_id,
        "actionRequestId": result.action_request_id,
        "approvalRequestId": result.approval_request_id,
        "reason": result.reason,
        "parameters": dict(parameters),
        "toolCallId": tool_call_id,
        "message": (
            "Waiting for a human approver in AgentPermit. Resume this run after they have decided; "
            "the resume value is not used."
        ),
    }


def _langgraph_interrupt(config: Mapping[str, Any] | None) -> Callable[[Any], Any]:
    """LangGraph's ``interrupt``, made to work wherever the tool is running.

    ``interrupt`` finds the current run through a context variable. In an async tool
    on Python 3.10 that variable does not reach the tool's task, and ``interrupt``
    fails with "Called get_config outside of a runnable context". The tool is handed
    the same run configuration as an argument, so it is put in place for the call.
    """
    try:
        from langchain_core.runnables.config import var_child_runnable_config
        from langgraph.types import interrupt
    except ImportError as exc:  # pragma: no cover - exercised only without langgraph installed
        raise ConfigurationError(
            'on_approval="interrupt" needs LangGraph: pip install "agentpermit[langgraph]"'
        ) from exc

    def pause(value: Any) -> Any:
        if config is None or var_child_runnable_config.get() is not None:
            return interrupt(value)
        token = var_child_runnable_config.set(config)  # type: ignore[arg-type]
        try:
            return interrupt(value)
        finally:
            var_child_runnable_config.reset(token)

    return pause


def _args_model(spec: ActionSpec, tool_name: str) -> Any:
    """A pydantic model whose JSON schema is the action's own, property for property.

    Values are typed ``Any`` and carried through untouched - no coercion of ``"750"``
    into ``750`` - and are checked against the schema in the tool body. The tool-call
    id is injected by LangChain and never shown to the model.

    Optional parameters default to the :class:`_Missing` sentinel, so "not supplied"
    and an explicit null can be told apart. It is a plain default on purpose:
    langchain-core 1.0 drops a ``default_factory`` when it derives the model-facing
    schema, which made every optional parameter come out required.
    """
    schema = spec.parameters_schema
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = set(spec.required)
    fields: dict[str, Any] = {}
    for name, prop in properties.items():
        if name == "tool_call_id":
            raise ConfigurationError(
                f"action {spec.action_id!r} has a parameter named 'tool_call_id', which the LangChain "
                "adapter reserves; call it through the client instead"
            )
        annotation = Annotated[Any, WithJsonSchema(dict(prop) if isinstance(prop, Mapping) else {})]
        if name in required:
            fields[name] = (annotation, ...)
        else:
            fields[name] = (annotation, Field(default=_ABSENT))
    fields["tool_call_id"] = (Annotated[str, InjectedToolCallId], ...)
    extra: Literal["forbid", "allow"] = "forbid" if schema.get("additionalProperties") is False else "allow"
    return create_model(f"{tool_name}_Args", __config__=ConfigDict(extra=extra, arbitrary_types_allowed=True), **fields)


def _drops_null(spec: ActionSpec) -> frozenset[str]:
    """Optional parameters for which an explicit null means "not given".

    Models often send null for an optional argument they have nothing to say about.
    Unless the action's schema accepts null there, sending it on would get the whole
    request denied as ``INVALID_PARAMETERS``, so it is left out instead. A null for a
    required parameter is kept, and reported by the pre-check.
    """
    properties = spec.parameters_schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = set(spec.required)
    drops = set()
    for name, prop in properties.items():
        if name in required or not isinstance(prop, Mapping):
            continue
        kind, options = prop.get("type"), prop.get("enum")
        accepts_null = (
            kind is None
            or kind == "null"
            or (isinstance(kind, list) and "null" in kind)
            or ("const" in prop and prop["const"] is None)
            or (isinstance(options, list) and None in options)
        )
        if not accepts_null:
            drops.add(name)
    return frozenset(drops)


def governed_tool(
    client: AnyClient,
    action: ActionSpec,
    *,
    name: str | None = None,
    description: str | None = None,
    on_approval: OnApproval = "return",
    approval_timeout: float = 300.0,
    poll_interval: float = 2.0,
    key_namespace: str | None = None,
    idempotency_key_fn: Callable[[KeyContext], str] | None = None,
    initiating_user_fn: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> StructuredTool:
    """Wrap one governed action as a LangChain tool.

    Parameters
    ----------
    client:
        An :class:`~agentpermit.AgentPermitClient` (the tool runs synchronously) or an
        :class:`~agentpermit.AsyncAgentPermitClient` (the tool is a coroutine).
    action:
        The action to expose, from ``client.list_actions()``.
    on_approval:
        What the tool does when the gateway asks for a human approver:

        ``"return"`` (default)
            Answer the model straight away that the request is awaiting sign-off.
            Works in any runtime. Pair it with :func:`action_status_tool` so the agent
            can follow up.
        ``"wait"``
            Block for up to ``approval_timeout`` seconds, polling the gateway.
        ``"interrupt"``
            Pause the LangGraph run (needs a checkpointer). Resume it once someone
            has decided; the tool then returns the real outcome.
    key_namespace:
        Mixed into every idempotency key, to keep environments or applications that
        share a thread-id space apart.
    idempotency_key_fn:
        Replace the default key derivation (thread id + tool-call id). Must return the
        same key whenever the same tool call is run again.
    initiating_user_fn:
        Given the run's config, return the id of the person the agent is acting for.
        It is recorded with the request and used for separation of duties - the same
        person cannot approve their own request.
    """
    if on_approval not in ("return", "wait", "interrupt"):
        raise ConfigurationError('on_approval must be "return", "wait" or "interrupt"')
    tool_name = name or tool_name_for(action.action_id)
    model = _args_model(action, tool_name)
    drops_null = _drops_null(action)
    is_async = isinstance(client, AsyncAgentPermitClient)

    def prepare(
        config: Mapping[str, Any] | None, kwargs: dict[str, Any]
    ) -> tuple[str, dict[str, Any], str, str | None, list[str]]:
        tool_call_id = str(kwargs.pop("tool_call_id"))
        parameters = {k: v for k, v in kwargs.items() if v is not _ABSENT and not (v is None and k in drops_null)}
        problems = action.validate(parameters)
        cfg: Mapping[str, Any] = config or {}
        if idempotency_key_fn is not None:
            key = idempotency_key_fn(KeyContext(action.action_id, tool_call_id, _thread_id(cfg), parameters, cfg))
        else:
            key = derive_idempotency_key(
                "langchain",
                key_namespace or "",
                _thread_id(cfg) or f"process:{_PROCESS_NAMESPACE}",
                action.action_id,
                tool_call_id,
            )
        user = initiating_user_fn(cfg) if initiating_user_fn is not None else None
        return tool_call_id, parameters, key, user, problems

    def run(config: RunnableConfig, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        assert isinstance(client, AgentPermitClient)
        tool_call_id, parameters, key, user, problems = prepare(config, kwargs)
        if problems:
            return _invalid_arguments(action.action_id, problems)

        def ask() -> ActionResult:
            return client.request_action(action.action_id, parameters, idempotency_key=key, initiating_user_id=user)

        result = ask()
        if on_approval == "interrupt":
            interrupt = _langgraph_interrupt(config)
            while not result.terminal:
                if result.pending_approval:
                    interrupt(_interrupt_payload(result, parameters, tool_call_id))
                    result = ask()
                else:
                    result = client.wait_for_outcome(result, timeout=approval_timeout, poll_interval=poll_interval)
                    if not result.terminal:
                        break
        elif on_approval == "wait" and not result.terminal:
            result = client.wait_for_outcome(result, timeout=approval_timeout, poll_interval=poll_interval)
        elif result.outcome is Outcome.IN_PROGRESS:
            result = client.wait_for_outcome(result, timeout=min(approval_timeout, 30.0), poll_interval=poll_interval)
        return _content_for(result), result.to_dict()

    async def arun(config: RunnableConfig, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        assert isinstance(client, AsyncAgentPermitClient)
        tool_call_id, parameters, key, user, problems = prepare(config, kwargs)
        if problems:
            return _invalid_arguments(action.action_id, problems)

        async def ask() -> ActionResult:
            return await client.request_action(
                action.action_id, parameters, idempotency_key=key, initiating_user_id=user
            )

        result = await ask()
        if on_approval == "interrupt":
            interrupt = _langgraph_interrupt(config)
            while not result.terminal:
                if result.pending_approval:
                    interrupt(_interrupt_payload(result, parameters, tool_call_id))
                    result = await ask()
                else:
                    result = await client.wait_for_outcome(
                        result, timeout=approval_timeout, poll_interval=poll_interval
                    )
                    if not result.terminal:
                        break
        elif on_approval == "wait" and not result.terminal:
            result = await client.wait_for_outcome(result, timeout=approval_timeout, poll_interval=poll_interval)
        elif result.outcome is Outcome.IN_PROGRESS:
            result = await client.wait_for_outcome(
                result, timeout=min(approval_timeout, 30.0), poll_interval=poll_interval
            )
        return _content_for(result), result.to_dict()

    summary = description or action.description
    full_description = (
        f"{summary} (governed action {action.action_id}). The request is checked by policy before "
        "anything happens: it may be carried out, refused, or sent to a human for approval. The tool's "
        'answer says which. Never assume the action happened unless the answer\'s status is "executed".'
    )
    return StructuredTool.from_function(
        func=None if is_async else run,
        coroutine=arun if is_async else None,
        name=tool_name,
        description=full_description,
        args_schema=model,
        infer_schema=False,
        response_format="content_and_artifact",
        metadata={"agentpermit_action_id": action.action_id},
    )


def _build_all(client: AnyClient, specs: list[ActionSpec], options: Mapping[str, Any]) -> list[StructuredTool]:
    tools: list[StructuredTool] = []
    seen: dict[str, str] = {}
    for spec in specs:
        tool = governed_tool(client, spec, **options)
        if tool.name in seen:
            raise ConfigurationError(
                f"actions {seen[tool.name]!r} and {spec.action_id!r} both map to the tool name "
                f"{tool.name!r}; build them one at a time with governed_tool(name=...)"
            )
        seen[tool.name] = spec.action_id
        tools.append(tool)
    return tools


def _split(actions: Iterable[str | ActionSpec]) -> tuple[list[str | ActionSpec], list[str]]:
    wanted = list(actions)
    if not wanted:
        raise ConfigurationError("name at least one action to expose as a tool")
    return wanted, [a for a in wanted if isinstance(a, str)]


def _resolve(wanted: list[str | ActionSpec], fetched: list[ActionSpec]) -> list[ActionSpec]:
    by_id = {spec.action_id.lower(): spec for spec in fetched}
    return [a if isinstance(a, ActionSpec) else by_id[a.lower()] for a in wanted]


def governed_tools(
    client: AgentPermitClient, actions: Iterable[str | ActionSpec], **options: Any
) -> list[StructuredTool]:
    """Build governed tools for the named actions.

    ``actions`` is required: give an agent the actions it needs, not the whole
    catalog. Ids are looked up with ``client.list_actions()``; an id the gateway does
    not list raises ``LookupError``. ``options`` are those of :func:`governed_tool`::

        tools = governed_tools(permit, ["Refund.Issue"], on_approval="interrupt")
    """
    wanted, ids = _split(actions)
    fetched = client.list_actions(only=ids) if ids else []
    return _build_all(client, _resolve(wanted, fetched), options)


async def agoverned_tools(
    client: AsyncAgentPermitClient, actions: Iterable[str | ActionSpec], **options: Any
) -> list[StructuredTool]:
    """:func:`governed_tools` for an :class:`~agentpermit.AsyncAgentPermitClient`."""
    wanted, ids = _split(actions)
    fetched = await client.list_actions(only=ids) if ids else []
    return _build_all(client, _resolve(wanted, fetched), options)


def action_status_tool(client: AnyClient, *, name: str = "AgentPermit_GetActionStatus") -> StructuredTool:
    """A tool that reports where an earlier request stands, by its ``actionRequestId``.

    For agents built with ``on_approval="return"``: when the user asks whether their
    request was approved, the agent can look instead of guessing.
    """
    description = (
        "Check the current status of an earlier governed action request, by the actionRequestId a "
        "previous tool answer returned. Use it when the user asks whether a request awaiting approval "
        "has been decided. It never performs the action."
    )

    def run(actionRequestId: str) -> tuple[str, dict[str, Any]]:
        assert isinstance(client, AgentPermitClient)
        result = client.get_status(actionRequestId)
        return _content_for(result), result.to_dict()

    async def arun(actionRequestId: str) -> tuple[str, dict[str, Any]]:
        assert isinstance(client, AsyncAgentPermitClient)
        result = await client.get_status(actionRequestId)
        return _content_for(result), result.to_dict()

    is_async = isinstance(client, AsyncAgentPermitClient)
    return StructuredTool.from_function(
        func=None if is_async else run,
        coroutine=arun if is_async else None,
        name=name,
        description=description,
        response_format="content_and_artifact",
    )
