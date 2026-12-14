"""Canonical JSON and payload hashing, matching the gateway byte for byte.

The gateway freezes every request's ``parameters`` into a SHA-256 *payload hash*
(``backend/src/AgentPermit.Gateway/Common/CanonicalJson.cs``). That hash is what an
approver signs off on, what the receipt records and what the gateway re-verifies
before it executes. This module reproduces the same canonical form so a caller can
check that the gateway hashed exactly what was sent.

Canonical form:

* object keys sorted by UTF-16 code unit (``StringComparer.Ordinal``), no whitespace;
* strings escaped like the gateway does (``"`` ``\\`` and control characters only);
* **numbers keep the text they were sent with** - ``750`` and ``750.0`` are different
  payloads. This is why the SDK serialises parameters itself (see :func:`dumps`)
  instead of handing them to a general-purpose JSON encoder: the text on the wire and
  the text that is hashed must be the same.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

__all__ = ["dumps", "canonicalize", "hash_text", "payload_hash"]


def _number_text(value: int | float | Decimal) -> str:
    """The JSON text for a number. One function, used for the wire and for the hash."""
    if isinstance(value, bool):  # bool is an int subclass; never treat it as a number
        raise TypeError("booleans are not numbers")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("parameters cannot contain NaN or Infinity")
        text = format(value, "f") if -7 < value.adjusted() < 29 else str(value)
        # Decimal('1E+2') prints as '1E+2', which is valid JSON; 'f' formatting keeps
        # ordinary money amounts readable ('750.10') and exact.
        return text
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("parameters cannot contain NaN or Infinity")
        return repr(value)
    raise TypeError(f"unsupported number type: {type(value).__name__}")


def _string_text(value: str) -> str:
    """Escape a string the way ``CanonicalJson.WriteJsonString`` does."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        elif 0xD800 <= code <= 0xDFFF:
            raise ValueError("parameters cannot contain an unpaired surrogate character")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _utf16_key(name: str) -> bytes:
    # StringComparer.Ordinal compares UTF-16 code units. That differs from code point
    # order only for characters outside the Basic Multilingual Plane, but "almost the
    # same hash" is not a hash.
    return name.encode("utf-16-be")


def _write(value: Any, out: list[str], *, sort_keys: bool) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, str):
        out.append(_string_text(value))
    elif isinstance(value, (int, float, Decimal)):
        out.append(_number_text(value))
    elif isinstance(value, Mapping):
        keys = list(value.keys())
        for key in keys:
            if not isinstance(key, str):
                raise TypeError(f"parameter names must be strings, got {type(key).__name__}")
        if sort_keys:
            keys.sort(key=_utf16_key)
        out.append("{")
        for index, key in enumerate(keys):
            if index:
                out.append(",")
            out.append(_string_text(key))
            out.append(":")
            _write(value[key], out, sort_keys=sort_keys)
        out.append("}")
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out, sort_keys=sort_keys)
        out.append("]")
    else:
        raise TypeError(
            f"parameters must be JSON values (dict, list, str, int, float, Decimal, bool, None); "
            f"got {type(value).__name__}"
        )


def dumps(value: Any) -> str:
    """Serialise ``value`` to compact JSON, preserving key order.

    This is the text the SDK puts on the wire for ``parameters``. Numbers are written
    by the same routine :func:`canonicalize` uses, so the payload hash can be
    reproduced exactly. ``Decimal`` is supported and written without loss, which is
    what money amounts should use.
    """
    out: list[str] = []
    _write(value, out, sort_keys=False)
    return "".join(out)


def canonicalize(value: Any) -> str:
    """The canonical JSON text of ``value`` (sorted keys, no whitespace)."""
    out: list[str] = []
    _write(value, out, sort_keys=True)
    return "".join(out)


def hash_text(text: str) -> str:
    """Uppercase hex SHA-256 of ``text`` as UTF-8 (the gateway's ``HashRaw``)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


def payload_hash(parameters: Mapping[str, Any]) -> str:
    """The payload hash the gateway computes for ``parameters``.

    Compare it with ``ActionResult.payload_hash`` to confirm the gateway recorded the
    payload you sent (``ActionResult.payload_hash_verified`` does this for you).
    """
    return hash_text(canonicalize(parameters))
