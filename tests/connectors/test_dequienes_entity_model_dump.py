"""DeQuienesEntity.model_dump contract (MEDIUM-2, RED).

Prompt-cache keys hash the JSON-serialised tool output. Adding the new
``found: bool = True`` field in the auditors-reference rewrite causes
every happy-path ``model_dump()`` call to emit a ``found: true`` key —
invalidating all pre-PR cache entries byte-for-byte.

MEDIUM-2: on the happy path (``found is True``), drop the key from the
dump so the serialised shape matches the pre-PR output. On the 404
sentinel path (``found is False``), keep the key so callers can branch.
"""

from __future__ import annotations

from audit_agents.connectors.types import DeQuienesEntity


def test_model_dump_happy_path_omits_found_key() -> None:
    """Happy-path model_dump must not contain a `found` key.

    Pre-PR the model had no `found` field. Adding one as `True` by
    default would shift every cached LLM prompt byte-for-byte, wiping
    cache hit rates. The override strips the key when True.
    """
    entity = DeQuienesEntity(rut="11111111-1", name="Entity A", status="active")
    dumped = entity.model_dump()

    assert "found" not in dumped, f"expected `found` key absent on happy path, got: {dumped}"
    assert dumped["rut"] == "11111111-1"
    assert dumped["name"] == "Entity A"
    assert dumped["status"] == "active"


def test_model_dump_not_found_sentinel_keeps_found_false() -> None:
    """404-sentinel entities must dump `found: False` so callers can branch.

    The whole point of the `found` flag is that callers read
    `entity.model_dump()["found"]` when they can't know up-front whether
    the RUT existed; stripping it on False would lose that signal.
    """
    entity = DeQuienesEntity(rut="11111111-1", found=False)
    dumped = entity.model_dump()

    assert dumped["found"] is False
    assert dumped["rut"] == "11111111-1"


def test_model_dump_default_constructor_omits_found() -> None:
    """A bare constructor (``DeQuienesEntity(rut=...)``) defaults to found=True.

    MEDIUM-2: since the default is True, the dump must strip the key.
    """
    entity = DeQuienesEntity(rut="22222222-2")
    dumped = entity.model_dump()

    assert "found" not in dumped
    assert dumped["rut"] == "22222222-2"


def test_model_dump_explicit_true_also_omits_found() -> None:
    """Explicitly-passed found=True must still be stripped — default-or-not,
    True is True and we want pre-PR cache-key parity."""
    entity = DeQuienesEntity(rut="33333333-3", found=True)
    dumped = entity.model_dump()

    assert "found" not in dumped
