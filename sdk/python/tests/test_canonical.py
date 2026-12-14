"""Canonical JSON and the payload hash (the gateway's CanonicalJson.cs, in Python)."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

import pytest

from agentpermit import canonical, payload_hash


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


def test_keys_are_sorted_and_whitespace_removed() -> None:
    value = {"reason": "Damaged item", "amount": 100, "customerId": "CUST-1", "currency": "AED"}
    expected = '{"amount":100,"currency":"AED","customerId":"CUST-1","reason":"Damaged item"}'
    assert canonical.canonicalize(value) == expected
    assert payload_hash(value) == sha(expected)


def test_hash_is_uppercase_hex_and_order_independent() -> None:
    a = payload_hash({"a": 1, "b": {"y": [1, 2], "x": None}})
    b = payload_hash({"b": {"x": None, "y": [1, 2]}, "a": 1})
    assert a == b
    assert len(a) == 64 and a == a.upper()


def test_array_order_matters() -> None:
    assert payload_hash({"a": [1, 2]}) != payload_hash({"a": [2, 1]})


def test_numbers_keep_their_text() -> None:
    # The gateway hashes a number as it was sent: 750 and 750.0 are different payloads.
    assert canonical.canonicalize({"amount": 750}) == '{"amount":750}'
    assert canonical.canonicalize({"amount": 750.0}) == '{"amount":750.0}'
    assert payload_hash({"amount": 750}) != payload_hash({"amount": 750.0})


def test_wire_text_and_hash_text_agree_on_numbers() -> None:
    value = {"z": 1.5, "a": 10**20, "m": Decimal("750.10"), "n": -0.25, "e": 1e-07, "big": 1.5e16}
    wire = canonical.dumps(value)
    assert json.loads(wire) == {"z": 1.5, "a": 10**20, "m": 750.10, "n": -0.25, "e": 1e-07, "big": 1.5e16}
    # every number literal on the wire appears unchanged in the canonical form
    for literal in ("1.5", "100000000000000000000", "750.10", "-0.25", "1e-07", "1.5e+16"):
        assert literal in wire and literal in canonical.canonicalize(value)


def test_decimal_is_written_exactly() -> None:
    assert canonical.dumps({"amount": Decimal("750.10")}) == '{"amount":750.10}'
    assert canonical.dumps({"amount": Decimal("1E+2")}) == '{"amount":100}'
    assert canonical.dumps({"amount": Decimal("0.000001")}) == '{"amount":0.000001}'
    assert json.loads(canonical.dumps({"amount": Decimal("1E+40")})) == {"amount": 1e40}


def test_booleans_and_null() -> None:
    assert canonical.canonicalize({"t": True, "f": False, "n": None}) == '{"f":false,"n":null,"t":true}'


def test_strings_are_escaped_like_the_gateway() -> None:
    value = {"s": 'q"b\\s\n\r\t\b\f\x01/é😀\x7f'}
    assert canonical.canonicalize(value) == '{"s":"q\\"b\\\\s\\n\\r\\t\\b\\f\\u0001/é😀\x7f"}'
    # and the wire form round-trips through a standard JSON parser
    assert json.loads(canonical.dumps(value)) == value


def test_keys_sort_by_utf16_code_unit() -> None:
    # U+FFFF sorts after U+1F600 by code point but before it by UTF-16 code unit
    # (0xFFFF > 0xD83D), which is how StringComparer.Ordinal orders them.
    text = canonical.canonicalize({"￿": 1, "\U0001f600": 2})
    assert text.index("\U0001f600") < text.index("￿")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity")])
def test_non_finite_numbers_are_rejected(bad: object) -> None:
    with pytest.raises(ValueError):
        canonical.dumps({"amount": bad})


def test_unsupported_values_are_rejected() -> None:
    with pytest.raises(TypeError):
        canonical.dumps({"when": object()})
    with pytest.raises(TypeError):
        canonical.dumps({1: "numeric key"})
    with pytest.raises(TypeError):
        canonical.dumps({"data": b"bytes"})
    with pytest.raises(ValueError):
        canonical.dumps({"s": "\ud800"})


def test_tuples_and_nested_structures() -> None:
    assert canonical.dumps({"a": (1, 2), "b": [{"c": []}, {}]}) == '{"a":[1,2],"b":[{"c":[]},{}]}'
