"""The action catalog, as an agent sees it.

An agent discovers what it may ask for through the gateway's MCP front door
(``POST /mcp``, ``tools/list``): every governed action with its parameter schema.
That is the one catalog view available with the agent's own credentials - the admin
API needs a workspace role.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .errors import ProtocolError

__all__ = ["ActionSpec", "tool_name_for", "parse_tools_list", "validate_parameters"]

_IDEMPOTENCY_FIELD = "idempotencyKey"
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
#: OpenAI's function-calling limit; the tightest of the common model APIs.
MAX_TOOL_NAME_LENGTH = 64


@dataclass(frozen=True)
class ActionSpec:
    """One governed action: its id, what it is, and the parameters it takes."""

    action_id: str
    description: str
    #: JSON Schema for ``parameters`` - the gateway's own schema for the action, with
    #: the transport-level ``idempotencyKey`` removed (the SDK supplies that).
    parameters_schema: Mapping[str, Any]
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def tool_name(self) -> str:
        return tool_name_for(self.action_id)

    @property
    def required(self) -> tuple[str, ...]:
        required = self.parameters_schema.get("required")
        return tuple(r for r in required if isinstance(r, str)) if isinstance(required, list) else ()

    def validate(self, parameters: Mapping[str, Any]) -> list[str]:
        """Problems with ``parameters`` against this action's schema (empty when valid).

        A local pre-check. The gateway validates again and is the authority; checking
        first means a malformed call is corrected before it is sent, instead of being
        recorded as an ``INVALID_PARAMETERS`` denial that counts against the agent.
        """
        return validate_parameters(self.parameters_schema, parameters)


def tool_name_for(action_id: str) -> str:
    """A model-safe tool name for an action id.

    Action ids are dotted (``Refund.Issue``). The MCP specification allows dots in
    tool names, but the function-calling APIs of the major model providers accept only
    letters, digits, ``_`` and ``-`` (and at most 64 characters), so a dotted name is
    rejected before the model ever sees the tool. ``Refund.Issue`` becomes
    ``Refund_Issue``.
    """
    name = _UNSAFE.sub("_", action_id.strip())
    if not name:
        raise ValueError("action_id is empty")
    return name[:MAX_TOOL_NAME_LENGTH]


def parse_tools_list(result: Mapping[str, Any], *, only: Iterable[str] | None = None) -> list[ActionSpec]:
    """Turn an MCP ``tools/list`` result into :class:`ActionSpec` objects.

    ``only`` filters by action id (case-insensitive) and preserves the requested
    order. Asking for an action the gateway does not list is an error: silently
    returning fewer tools would hide a misconfiguration.
    """
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise ProtocolError("the gateway's tools/list result has no 'tools' array")

    specs: dict[str, ActionSpec] = {}
    for tool in tools:
        if not isinstance(tool, Mapping) or not isinstance(tool.get("name"), str):
            continue
        action_id = tool["name"]
        schema = tool.get("inputSchema")
        parameters = (
            copy.deepcopy(dict(schema)) if isinstance(schema, Mapping) else {"type": "object", "properties": {}}
        )
        parameters.setdefault("type", "object")
        properties = parameters.get("properties")
        if isinstance(properties, dict):
            properties.pop(_IDEMPOTENCY_FIELD, None)
        else:
            parameters["properties"] = {}
        required = parameters.get("required")
        if isinstance(required, list):
            parameters["required"] = [r for r in required if r != _IDEMPOTENCY_FIELD]
        description = tool.get("description")
        specs[action_id.lower()] = ActionSpec(
            action_id=action_id,
            description=description if isinstance(description, str) and description else action_id,
            parameters_schema=parameters,
            raw=dict(tool),
        )

    if only is None:
        return sorted(specs.values(), key=lambda s: s.action_id.lower())

    wanted = list(only)
    missing = [a for a in wanted if a.lower() not in specs]
    if missing:
        raise LookupError(
            "the gateway does not list these actions: "
            + ", ".join(sorted(missing))
            + ". Check the action ids against the catalog."
        )
    return [specs[a.lower()] for a in wanted]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if _is_number(value):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return type(value).__name__


def _matches_type(expected: str, value: Any) -> bool:
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return _is_number(value)
    if expected == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        if isinstance(value, float):
            return math.isfinite(value) and value.is_integer()
        return isinstance(value, Decimal) and value == value.to_integral_value()
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return bool(a == b)


def validate_parameters(schema: Mapping[str, Any], value: Any, path: str = "$") -> list[str]:
    """Check ``value`` against the JSON Schema keywords the action catalog uses.

    Covers ``type``, ``required``, ``properties``, ``additionalProperties: false``,
    ``items``, ``minLength`` / ``maxLength``, ``minimum`` / ``maximum``,
    ``exclusiveMinimum`` / ``exclusiveMaximum``, ``const`` and ``enum``. Values are
    checked as given: a number sent as a string is reported, never converted.
    """
    errors: list[str] = []
    _check(schema, value, path, errors)
    return errors


_BOUNDS = (
    ("minimum", "must be at least"),
    ("maximum", "must be at most"),
    ("exclusiveMinimum", "must be greater than"),
    ("exclusiveMaximum", "must be less than"),
)


def _breaks_bound(keyword: str, number: Decimal, bound: Decimal) -> bool:
    if keyword == "minimum":
        return number < bound
    if keyword == "maximum":
        return number > bound
    if keyword == "exclusiveMinimum":
        return number <= bound
    return number >= bound  # exclusiveMaximum


def _check(schema: Mapping[str, Any], value: Any, path: str, errors: list[str]) -> None:
    expected = schema.get("type")
    if isinstance(expected, str) and not _matches_type(expected, value):
        errors.append(f"{path}: expected {expected} but got {_type_name(value)}")
        return

    if isinstance(value, Mapping):
        properties = schema.get("properties")
        properties = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in value:
                    errors.append(f"{path}: missing required property '{name}'")
        additional_allowed = schema.get("additionalProperties") is not False
        for name, member in value.items():
            if name in properties and isinstance(properties[name], Mapping):
                _check(properties[name], member, f"{path}.{name}", errors)
            elif not additional_allowed:
                errors.append(f"{path}: property '{name}' is not allowed")
    elif isinstance(value, (list, tuple)):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(value):
                _check(items, item, f"{path}[{index}]", errors)
    elif isinstance(value, str):
        minimum, maximum = schema.get("minLength"), schema.get("maxLength")
        if isinstance(minimum, int) and len(value) < minimum:
            errors.append(f"{path}: must be at least {minimum} character(s)")
        if isinstance(maximum, int) and len(value) > maximum:
            errors.append(f"{path}: must be at most {maximum} character(s)")
    elif _is_number(value):
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        if not number.is_finite():
            errors.append(f"{path}: must be a finite number")
        else:
            for keyword, label in _BOUNDS:
                bound = schema.get(keyword)
                if _is_number(bound) and _breaks_bound(keyword, number, Decimal(str(bound))):
                    errors.append(f"{path}: {label} {bound}")

    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{path}: must be exactly {schema['const']!r}")
    options = schema.get("enum")
    if isinstance(options, list) and not any(_same(value, option) for option in options):
        errors.append(f"{path}: must be one of {options!r}")
