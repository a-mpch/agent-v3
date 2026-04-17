"""Supplier RUT resolver state machine — one test per method.

Each test primes the Toolbox mocks so exactly one branch of the waterfall
fires and asserts the `SupplierRutResolution.method` matches expectation.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from ._helpers import FakeCache, invoke_tool, make_fake_toolbox

# ---------------------------------------------------------------------------
# Double for ChilecompraRepo — only the method used by resolve_supplier_rut.
# ---------------------------------------------------------------------------


@dataclass
class _FakeChilecompra:
    exact_rut: str | None = None  # if set, mv_rut_search returns this
    raises: BaseException | None = None
    calls: int = 0

    async def search_by_name_exact(self, name: str) -> str | None:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return self.exact_rut


# ---------------------------------------------------------------------------
# Double for DeQuienesClient — controls which search strategy hits.
# ---------------------------------------------------------------------------


@dataclass
class _FakeDeQuienes:
    entity_by_rut: dict[str, dict[str, object]] = field(default_factory=dict)
    exact_results: list[dict[str, object]] = field(default_factory=list)
    fuzzy_results: list[dict[str, object]] = field(default_factory=list)
    prefix_results: list[dict[str, object]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)

    async def entity(self, rut: str) -> dict[str, object]:
        self.calls.append(f"entity:{rut}")
        if rut in self.entity_by_rut:
            return self.entity_by_rut[rut]
        raise KeyError(rut)

    async def search_exact(self, query: str) -> list[dict[str, object]]:
        self.calls.append(f"exact:{query}")
        return self.exact_results

    async def search_fuzzy(self, query: str) -> list[dict[str, object]]:
        self.calls.append(f"fuzzy:{query}")
        return self.fuzzy_results

    async def search_prefix(self, query: str) -> list[dict[str, object]]:
        self.calls.append(f"prefix:{query}")
        return self.prefix_results


class _RecorderBucket:
    def __init__(self) -> None:
        self.acquires = 0

    async def acquire(self, max_wait_sec: float | None = None) -> None:
        self.acquires += 1


def _tool() -> object:
    from audit_agents.tools import ALL_TOOLS

    for t in ALL_TOOLS:
        if t.name == "resolve_supplier_rut":
            return t
    raise AssertionError("resolve_supplier_rut not in ALL_TOOLS")


# Valid fixture RUTs (verified digits): "11111111-1", "22222222-2".
_RUT_PRIMARY = "11111111-1"
_RUT_OTHER = "22222222-2"


async def test_hint_verified_short_circuits_everything() -> None:
    dq = _FakeDeQuienes(
        entity_by_rut={
            _RUT_PRIMARY: {"rut": _RUT_PRIMARY, "name": "ACME SPA"},
        },
    )
    cc = _FakeChilecompra()
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
        cache=FakeCache(),
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "ACME SPA", "rut_hint": _RUT_PRIMARY})

    assert result.method == "hint_verified"
    assert result.resolved_rut == _RUT_PRIMARY
    assert cc.calls == 0, "hint_verified must short-circuit before chilecompra"
    assert bucket.acquires >= 1, "DeQuienes call must acquire the shared bucket (I5)"


async def test_chilecompra_exact_when_hint_absent() -> None:
    dq = _FakeDeQuienes()
    cc = _FakeChilecompra(exact_rut=_RUT_PRIMARY)
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "ACME SPA"})

    assert result.method == "chilecompra_exact"
    assert result.resolved_rut == _RUT_PRIMARY
    assert cc.calls == 1
    assert dq.calls == [], "chilecompra_exact must not call DeQuienes"
    assert bucket.acquires == 0, "chilecompra_exact never needs the DQ bucket"


async def test_dq_exact_when_chilecompra_misses() -> None:
    dq = _FakeDeQuienes(
        exact_results=[{"rut": _RUT_PRIMARY, "name": "ACME SPA"}],
    )
    cc = _FakeChilecompra(exact_rut=None)  # chilecompra misses
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "ACME SPA"})

    assert result.method == "dq_exact"
    assert result.resolved_rut == _RUT_PRIMARY
    assert "exact:ACME SPA" in dq.calls
    assert bucket.acquires >= 1, "DQ call must acquire the shared bucket (I5)"


async def test_dq_fuzzy_ranked_with_sufficient_margin() -> None:
    dq = _FakeDeQuienes(
        exact_results=[],
        fuzzy_results=[
            {"rut": _RUT_PRIMARY, "name": "ACME SPA", "score": 0.95},
            {"rut": _RUT_OTHER, "name": "ACNE SPA", "score": 0.60},
        ],
    )
    cc = _FakeChilecompra(exact_rut=None)
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "ACME SPA"})

    assert result.method == "dq_fuzzy_ranked"
    assert result.resolved_rut == _RUT_PRIMARY
    assert any(c.startswith("fuzzy:") for c in dq.calls)
    assert bucket.acquires >= 2, "exact + fuzzy both acquire the bucket"


async def test_dq_prefix_fallback() -> None:
    # fuzzy returns tied candidates (margin < 0.15) so the algorithm falls
    # through to prefix.
    dq = _FakeDeQuienes(
        exact_results=[],
        fuzzy_results=[
            {"rut": _RUT_PRIMARY, "name": "ACME SPA", "score": 0.61},
            {"rut": _RUT_OTHER, "name": "ACNE SPA", "score": 0.60},
        ],
        prefix_results=[{"rut": _RUT_PRIMARY, "name": "ACME SPA"}],
    )
    cc = _FakeChilecompra(exact_rut=None)
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "ACME SPA"})

    assert result.method == "dq_prefix"
    assert result.resolved_rut == _RUT_PRIMARY
    assert any(c.startswith("prefix:") for c in dq.calls)


async def test_unresolved_when_everything_empty() -> None:
    dq = _FakeDeQuienes()  # all empty
    cc = _FakeChilecompra(exact_rut=None)
    bucket = _RecorderBucket()
    tb = make_fake_toolbox(
        chilecompra=cc,
        dequienes=dq,
        dq_bucket=bucket,
    )

    result = await invoke_tool(_tool(), tb, {"supplier_name": "GHOST CORP"})

    assert result.method == "unresolved"
    assert result.resolved_rut is None
    assert result.confidence == pytest.approx(0.0)
