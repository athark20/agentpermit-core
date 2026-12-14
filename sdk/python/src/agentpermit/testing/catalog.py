"""The action catalogue the gateway ships with, packaged for the test double.

A gateway loads its governed actions from ``config/`` at startup: the refund action its
quickstart uses, five finance actions, and a catalogue of 65 ready-made actions across
14 domains (banking, identity and access, HR, finance, procurement, customer service,
data, cloud operations, sales, healthcare, government, IT service management, treasury
and communications). This module carries the same definitions, so an agent for any of
those domains can be built and tested with no gateway::

    from agentpermit.testing import FakeGateway, catalog

    gateway = FakeGateway(agents=["bank-agent"], policy=catalog.sample_policy())
    permit = gateway.client("bank-agent")

    result = permit.request_action(
        "Card.Block", catalog.sample_parameters("Card.Block"), idempotency_key="case-481-block"
    )
    assert result.pending_approval  # HIGH consequence: one approver in the sample policy

The definitions are a copy: ``scripts/sync_catalog.py`` regenerates it and a test fails
when it and the repository disagree. A deployed gateway is the authority on what it has
registered; read that with ``client.list_actions()``.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from functools import lru_cache
from importlib import resources
from typing import Any

__all__ = [
    "TIERS",
    "definitions",
    "definition",
    "action_ids",
    "domains",
    "consequence_tier",
    "sample_parameters",
    "sample_policy",
]

#: Consequence tiers, mildest first. HIGH and CRITICAL are always enforced by the gateway.
TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH", "CRITICAL")

# ``ConsequenceTier.FromRiskLabel`` in the gateway: used only when a definition has no explicit tier.
_RISK_LABEL_TIERS: dict[str, str] = {
    "critical": "CRITICAL",
    **dict.fromkeys(("high", "financial", "payment", "payout", "irreversible", "destructive", "phi"), "HIGH"),
    **dict.fromkeys(("medium", "pii", "write", "mutate", "update"), "MEDIUM"),
    **dict.fromkeys(("low", "read", "readonly", "info", "informational", "lookup"), "LOW"),
}


@lru_cache(maxsize=1)
def _bundle() -> dict[str, Any]:
    text = (resources.files("agentpermit.testing") / "data" / "registry.json").read_text(encoding="utf-8")
    bundle: dict[str, Any] = json.loads(text)
    return bundle


def _all() -> list[dict[str, Any]]:
    """The packaged definitions themselves, not copies: for reading only."""
    return [entry["definition"] for entry in _bundle()["actions"]]


def _fold(label: str) -> str:
    return re.sub(r"[^a-z0-9]", "", label.lower())


def consequence_tier(definition: Mapping[str, Any]) -> str:
    """The tier the gateway gives an action definition: LOW, MEDIUM, HIGH or CRITICAL.

    An explicit ``consequenceTier`` wins; without one the tier is read from the ``risk``
    label; with neither, or with a value the gateway does not know, it is HIGH. That is
    the gateway's rule (``Domain/EnforcementPosture.cs``): unclassified means dangerous.
    """
    explicit = definition.get("consequenceTier")
    if isinstance(explicit, str):
        tier = explicit.strip().upper()
        return tier if tier in TIERS else "HIGH"
    risk = definition.get("risk")
    if not isinstance(risk, str) or not risk.strip():
        return "HIGH"
    return _RISK_LABEL_TIERS.get(risk.strip().lower(), "HIGH")


def domains() -> dict[str, int]:
    """Every domain in the catalogue with its number of actions, largest first."""
    counts: dict[str, int] = {}
    for item in _all():
        label = str(item.get("domain") or "")
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def definitions(*, domain: str | None = None, tier: str | None = None) -> list[dict[str, Any]]:
    """Action definitions, in the order the gateway loads them (copies: change them freely).

    ``domain`` keeps one domain (``"Banking"``, ``"Healthcare"``, ``"IdentityAccess"``;
    case and spacing are ignored, see :func:`domains` for the names). ``tier`` keeps one
    consequence tier (``"LOW"``, ``"MEDIUM"``, ``"HIGH"`` or ``"CRITICAL"``).
    """
    wanted_domain = None
    if domain is not None:
        wanted_domain = _fold(domain)
        known = {_fold(name) for name in domains()}
        if wanted_domain not in known:
            raise ValueError(f"unknown domain {domain!r}; the catalogue has: {', '.join(sorted(domains()))}")
    wanted_tier = None
    if tier is not None:
        wanted_tier = tier.strip().upper()
        if wanted_tier not in TIERS:
            raise ValueError(f"unknown tier {tier!r}; expected one of: {', '.join(TIERS)}")
    return [
        copy.deepcopy(item)
        for item in _all()
        if (wanted_domain is None or _fold(str(item.get("domain") or "")) == wanted_domain)
        and (wanted_tier is None or consequence_tier(item) == wanted_tier)
    ]


def action_ids(*, domain: str | None = None, tier: str | None = None) -> list[str]:
    """The ids of the catalogue's actions, filtered like :func:`definitions`."""
    return [str(item["actionId"]) for item in definitions(domain=domain, tier=tier)]


def definition(action_id: str) -> dict[str, Any]:
    """One action definition by id (ids are not case sensitive, as on the gateway)."""
    for item in _all():
        if str(item["actionId"]).lower() == action_id.lower():
            return copy.deepcopy(item)
    raise LookupError(f"the catalogue has no action {action_id!r}")


# ---------------------------------------------------------------------- sample parameters

# Values that read like the real thing for the catalogue's commonest fields. Anything not
# listed gets a value built from its name; every value is then fitted to the schema.
_STRING_EXAMPLES: dict[str, str] = {
    "currency": "AED",
    "buycurrency": "USD",
    "sellcurrency": "AED",
    "iban": "AE070331234567890123456",
    "newiban": "AE070331234567890123456",
    "toiban": "AE070331234567890123456",
    "swift": "DEMOAEAD",
    "fromaccount": "ACC-0001",
    "toaccount": "ACC-0002",
    "debitaccount": "6100-Expenses",
    "creditaccount": "2100-Payables",
    "accountname": "svc-reporting",
    "userprincipalname": "sam.lee@example.com",
    "to": "customer@example.com",
    "recipient": "Example Clinic Records Office",
    "approver": "finance.lead@example.com",
    "owner": "platform-team@example.com",
    "fullname": "Sam Lee",
    "displayname": "Sam Lee",
    "beneficiaryname": "Example Trading LLC",
    "vendorname": "Example Supplies LLC",
    "counterparty": "Example Supplies LLC",
    "reason": "Requested by the account holder",
    "justification": "Reviewed and documented by the case owner",
    "purpose": "Customer service request",
    "description": "Office equipment order",
    "summary": "Patch the payments service",
    "subject": "Your recent request",
    "change": "Allow HTTPS from the load balancer",
    "note": "Checked against the purchase order",
    "effectivedate": "2027-01-04",
    "startdate": "2027-01-04",
    "fromdate": "2027-01-04",
    "todate": "2027-01-15",
    "lastday": "2027-01-15",
    "period": "2027-01",
    "restorepoint": "2027-01-04T02:00:00Z",
    "channel": "email",
    "dealtype": "spot",
    "feetype": "late-payment",
    "field": "address",
    "newvalue": "12 Example Street",
    "newstatus": "verified",
    "newrating": "medium",
    "permittype": "trade-licence",
    "programme": "housing-support",
    "resourcetype": "storage-account",
    "resource": "crm-reporting",
    "role": "Analyst",
    "service": "payments-api",
    "version": "2027.1.0",
    "term": "12 months",
    "action": "export",
    "destination": "secure-archive",
    "dataset": "customers",
    "secretname": "payments-api-key",
}

_NUMBER_EXAMPLES: dict[str, int | float] = {
    "amount": 100,
    "totalamount": 25000,
    "estimatedamount": 400,
    "newlimit": 5000,
    "newprice": 950,
    "newsalary": 12000,
    "rate": 3.6725,
    "discountpercent": 10,
    "recordcount": 250,
    "audiencesize": 500,
    "headcount": 40,
    "itemcount": 12,
}

_ID_SUFFIX = re.compile(r"(Id|Number|Code|Ref)$")
_WORD = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def _words(name: str) -> list[str]:
    return [word.lower() for word in _WORD.findall(name)] or [name.lower()]


def _sample_string(name: str, schema: Mapping[str, Any]) -> str:
    text = _STRING_EXAMPLES.get(name.lower())
    if text is None:
        stem = _ID_SUFFIX.sub("", name)
        if stem and stem != name:
            text = "-".join(_words(stem)).upper() + "-1001"  # customerId -> CUSTOMER-1001
        else:
            text = "Sample " + " ".join(_words(name))  # medication -> Sample medication
    shortest, longest = schema.get("minLength"), schema.get("maxLength")
    if isinstance(shortest, int) and len(text) < shortest:
        text = text.ljust(shortest, "x")
    if isinstance(longest, int) and len(text) > longest:
        text = text[:longest]
    return text


def _bound(schema: Mapping[str, Any], keyword: str) -> float | None:
    """A numeric schema keyword, or ``None`` when it is absent or not a number."""
    value = schema.get(keyword)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _within(value: float, schema: Mapping[str, Any]) -> bool:
    low, above = _bound(schema, "minimum"), _bound(schema, "exclusiveMinimum")
    high, below = _bound(schema, "maximum"), _bound(schema, "exclusiveMaximum")
    if low is not None and value < low:
        return False
    if above is not None and value <= above:
        return False
    if high is not None and value > high:
        return False
    return below is None or value < below


def _sample_number(name: str, schema: Mapping[str, Any], whole: bool) -> int | float:
    preferred = _NUMBER_EXAMPLES.get(name.lower(), 1 if whole else 100)
    candidates: list[float] = [preferred]
    lows: list[float] = []
    highs: list[float] = []
    for keyword, step, side in (
        ("minimum", 0, lows),
        ("exclusiveMinimum", 1, lows),
        ("maximum", 0, highs),
        ("exclusiveMaximum", -1, highs),
    ):
        bound = _bound(schema, keyword)
        if bound is not None:
            candidates.append(bound + step)
            side.append(bound)
    if lows and highs:
        candidates.append((max(lows) + min(highs)) / 2)  # a narrow range such as 0 < n < 1
    for candidate in candidates:
        value = int(candidate) if whole else candidate
        if _within(value, schema):
            return value
    return int(preferred) if whole else preferred


def _sample_value(name: str, schema: Mapping[str, Any], include_optional: bool) -> Any:
    if "const" in schema:
        return copy.deepcopy(schema["const"])
    choices = schema.get("enum")
    if isinstance(choices, list) and choices:
        return copy.deepcopy(choices[0])
    kind = schema.get("type")
    if kind == "string":
        return _sample_string(name, schema)
    if kind in ("number", "integer"):
        return _sample_number(name, schema, whole=kind == "integer")
    if kind == "boolean":
        return True
    if kind == "null":
        return None
    if kind == "array":
        items = schema.get("items")
        return [_sample_value(name, items, include_optional)] if isinstance(items, Mapping) else []
    if kind == "object" or isinstance(schema.get("properties"), Mapping):
        return _sample_object(schema, include_optional)
    return _sample_string(name, schema)


def _sample_object(schema: Mapping[str, Any], include_optional: bool) -> dict[str, Any]:
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    listed = schema.get("required")
    required = [name for name in listed if isinstance(name, str)] if isinstance(listed, list) else []
    names = list(properties) if include_optional else [name for name in properties if name in required]
    # A required name the schema does not describe still has to be sent.
    names += [name for name in required if name not in properties]
    return {name: _sample_value(name, properties.get(name) or {"type": "string"}, include_optional) for name in names}


def sample_parameters(action: str | Mapping[str, Any], *, include_optional: bool = False) -> dict[str, Any]:
    """Parameters that satisfy an action's schema: a starting point for tests and demos.

    ``action`` is a catalogue action id, an action definition, or a parameter schema
    (such as ``ActionSpec.parameters_schema`` from a live gateway). By default only the
    required parameters are filled in; pass ``include_optional=True`` for all of them.
    The values are placeholders that fit the schema. They say nothing about what a
    policy will decide, except that the amounts are small.
    """
    if isinstance(action, str):
        schema: Any = definition(action).get("requestSchema")
    elif "requestSchema" in action:
        schema = action["requestSchema"]
    else:
        schema = action
    if not isinstance(schema, Mapping):
        return {}
    return _sample_object(schema, include_optional)


# ---------------------------------------------------------------------- sample policy


def _slug(action_id: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", action_id.lower()).strip("-")


def sample_policy() -> dict[str, Any]:
    """Rules for every catalogue action, so each domain can be tried end to end.

    A fresh gateway has rules for refunds only and denies everything else until rules
    are written. This policy fills that gap for tests and demos:

    * refunds, invoices, payments and vendor changes keep the rules of the repository's
      ``policies/refund-and-finance.snapshot.json`` (amount bands and all);
    * every other action gets one rule from its consequence tier: LOW and MEDIUM are
      allowed, HIGH needs one approver, CRITICAL needs two different approvers.

    It is a sample, not a recommendation: real rules depend on amounts, people and
    regulation that only the organisation knows. It has the shape the gateway
    publishes (``POST /api/policies/publish``), so the same rules can be tried there.
    """
    base = copy.deepcopy(_bundle()["policies"]["refund-and-finance"]["snapshot"])
    rules: list[dict[str, Any]] = list(base["rules"])
    covered = {str(rule.get("actionId") or "").lower() for rule in rules}
    priority = (max(int(rule.get("priority", 0)) for rule in rules) // 1000 + 1) * 1000
    for item in _all():
        action_id = str(item["actionId"])
        if action_id.lower() in covered:
            continue
        tier = consequence_tier(item)
        rule: dict[str, Any] = {
            "id": f"sample-{_slug(action_id)}",
            "name": f"{action_id}: sample rule for a {tier} consequence action",
            "priority": priority,
            "actionId": action_id,
            "conditions": [],
        }
        if tier in ("LOW", "MEDIUM"):
            rule.update(
                decision="ALLOW", approverRoles=[], reason=f"Sample policy: {tier} consequence actions run unattended."
            )
        else:
            role = f"{item.get('domain') or 'Action'}Approver"
            rule.update(decision="REQUIRE_APPROVAL", approverRoles=[role])
            if tier == "CRITICAL":
                rule.update(
                    requiredApprovals=2,
                    reason="Sample policy: CRITICAL consequence actions need two different approvers.",
                )
            else:
                rule.update(reason="Sample policy: HIGH consequence actions need one approver.")
        rules.append(rule)
        priority += 10
    return {"policyCode": "AgentPermit.CatalogSample", "version": "1.0.0", "defaultDecision": "DENY", "rules": rules}
