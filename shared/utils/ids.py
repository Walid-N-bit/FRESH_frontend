"""Identifier generation helpers.

Identifiers that cross the cloud API boundary are canonical UUID4 strings
because the server validates ``format: uuid``.  Prefixed identifiers remain
available for purely local records.
"""

from __future__ import annotations

import uuid


def new_uuid() -> str:
    """A canonical UUID4 string, as required by the cloud server."""

    return str(uuid.uuid4())


def new_id(prefix: str) -> str:
    """Return a short, unique, human-readable local identifier."""

    return f"{prefix}_{uuid.uuid4().hex}"


def new_event_id() -> str:
    return new_uuid()


def new_update_id() -> str:
    return new_uuid()


def new_transmission_id() -> str:
    return new_uuid()


def new_experiment_id() -> str:
    # Server-assigned in normal operation; kept for offline/test use.
    return new_uuid()


def new_batch_id() -> str:
    return new_id("bat")


def is_uuid(value: str | None) -> bool:
    if not value:
        return False
    try:
        uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return False
    return True
