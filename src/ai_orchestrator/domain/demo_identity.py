"""Server-owned identity for an accepted public template.

A task's field names are not an identity. Two unrelated briefs can ask for
`email_subject` and `email_body`, so selecting a canned deliverable from the
declared schema alone let a custom task inherit a department's answer and look
successful. The offline fixture is allowed only for the exact catalogue entry
the server accepted, and the server is the only party that may say so.

The identity therefore carries a digest of the canonical goal and the canonical
schema, plus the catalogue version. It is written into `task.input` at creation
and re-derived from the catalogue at execution; a client-supplied value is
never trusted.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

#: The `task.input` field carrying the server-owned identity.
DEMO_IDENTITY_FIELD = "demo_scenario"

#: Names the catalogue whose entries this identity may name, and its version.
#: Bumping either invalidates old identities rather than silently reusing them.
DEMO_CATALOGUE = "public-template-catalogue"
DEMO_CATALOGUE_VERSION = 1


def canonical_digest(value: object) -> str:
    """A stable SHA-256 over a JSON value, independent of dict ordering."""
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def demo_identity(
    key: str,
    goal: str,
    schema: dict[str, Any] | None,
) -> dict[str, Any]:
    """The identity the server stamps for one exact catalogue entry."""
    return {
        "key": key,
        "goal_sha256": canonical_digest(goal),
        "schema_sha256": canonical_digest(schema),
        "catalogue": DEMO_CATALOGUE,
        "catalogue_version": DEMO_CATALOGUE_VERSION,
    }


def demo_identity_matches(
    identity: object,
    *,
    key: str,
    goal: str,
    schema: dict[str, Any] | None,
) -> bool:
    """True only for the exact identity of this catalogue entry.

    Comparison is whole-dict equality, so a client that adds fields, drops the
    version marker, or supplies a different digest fails rather than passing on
    the key alone.
    """
    return identity == demo_identity(key, goal, schema)


__all__ = [
    "DEMO_CATALOGUE",
    "DEMO_CATALOGUE_VERSION",
    "DEMO_IDENTITY_FIELD",
    "canonical_digest",
    "demo_identity",
    "demo_identity_matches",
]
