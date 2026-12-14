"""Idempotency keys: caller-owned, one per logical action.

The gateway never invents a key (``ARCHITECTURE.md``, invariant 2). The caller decides
which calls are "the same action", and that is what makes retries safe: the same key
with the same payload replays the earlier result instead of acting twice.

Rules of thumb:

* Derive the key from something that identifies the business operation - an order id
  and a step, a ticket number, an agent framework's tool-call id. Use
  :func:`derive_idempotency_key`.
* Generate it **once**, outside any retry loop, and store it with the job. Use
  :func:`new_idempotency_key` only when nothing stable exists.
* Never reuse a key for a different payload. The gateway refuses that as
  ``IDEMPOTENCY_PAYLOAD_MISMATCH`` and counts it against the agent.
"""

from __future__ import annotations

import hashlib
import uuid

from .errors import ConfigurationError

__all__ = [
    "MIN_KEY_LENGTH",
    "MAX_KEY_LENGTH",
    "new_idempotency_key",
    "derive_idempotency_key",
    "validate_idempotency_key",
]

#: The gateway rejects shorter keys with HTTP 400.
MIN_KEY_LENGTH = 8
#: ``schemas/ActionRequest.schema.json`` caps the key at 200 characters.
MAX_KEY_LENGTH = 200


def new_idempotency_key(prefix: str = "ap") -> str:
    """A fresh random key. Call once per logical action, never inside a retry loop."""
    return f"{prefix}-{uuid.uuid4().hex}"


def derive_idempotency_key(*parts: object, prefix: str = "ap") -> str:
    """A deterministic key from the parts that identify one logical action.

    The same parts always give the same key, so a process that crashes and restarts
    (or an agent graph that resumes from a checkpoint) asks the gateway about the
    same action instead of creating a second one::

        key = derive_idempotency_key("order", order_id, "refund")

    Parts are length-prefixed before hashing, so ``("ab", "c")`` and ``("a", "bc")``
    give different keys.
    """
    if not parts:
        raise ConfigurationError("derive_idempotency_key needs at least one part")
    digest = hashlib.sha256()
    for part in parts:
        if part is None:
            raise ConfigurationError("derive_idempotency_key parts cannot be None")
        data = str(part).encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return f"{prefix}-{digest.hexdigest()[:40]}"


def validate_idempotency_key(key: object) -> str:
    """Return the trimmed key, or raise :class:`ConfigurationError` if it is unusable."""
    if not isinstance(key, str):
        raise ConfigurationError(
            "idempotency_key is required: pass a caller-owned key that identifies this logical action"
        )
    trimmed = key.strip()
    if len(trimmed) < MIN_KEY_LENGTH:
        raise ConfigurationError(f"idempotency_key must be at least {MIN_KEY_LENGTH} characters (got {len(trimmed)})")
    if len(trimmed) > MAX_KEY_LENGTH:
        raise ConfigurationError(f"idempotency_key must be at most {MAX_KEY_LENGTH} characters (got {len(trimmed)})")
    return trimmed
