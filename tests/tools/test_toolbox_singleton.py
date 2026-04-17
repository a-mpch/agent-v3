"""`build_toolbox` returns the same TokenBucket instance for every tool.

Within one Toolbox instance, every DeQuienes tool path that resolves
`ctx.context.dq_bucket` MUST see the same object identity. Otherwise
parallel workers would each honour their own 1 r/s slot and the real
DeQuienes server would see N x 1 r/s.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest


def _build(settings: object) -> object:
    from audit_agents.toolbox import build_toolbox

    return build_toolbox(settings)


@pytest.fixture
def fake_settings(tmp_path):  # type: ignore[no-untyped-def]
    """Minimal object matching the `Settings` attributes `build_toolbox` reads."""
    from types import SimpleNamespace

    class _Secret:
        def __init__(self, v: str) -> None:
            self._v = v

        def get_secret_value(self) -> str:
            return self._v

    return SimpleNamespace(
        chilecompra_dsn="postgresql://localhost/chilecompra_test",
        ministries_dsn="postgresql://localhost/ministries_test",
        dipres_dsn="postgresql://localhost/dipres_test",
        dequienes_api_key=_Secret("test-dq-key"),
        dequienes_base_url="https://dq.test",
        cache_root=tmp_path / "cache",
    )


def test_build_toolbox_returns_frozen_dataclass(fake_settings) -> None:  # type: ignore[no-untyped-def]
    tb = _build(fake_settings)
    with pytest.raises((AttributeError, Exception)):
        tb.dq_bucket = "hijacked"  # type: ignore[misc]


def test_build_toolbox_creates_single_token_bucket(fake_settings) -> None:  # type: ignore[no-untyped-def]
    """All tools resolving ctx.context.dq_bucket within one toolbox share id()."""
    tb = _build(fake_settings)
    # Identity property the DQ tools depend on.
    ref = tb.dq_bucket
    assert tb.dq_bucket is ref
    # Multiple attribute reads must not re-construct.
    assert id(tb.dq_bucket) == id(ref)


def test_build_toolbox_constructs_exactly_one_bucket_per_call(fake_settings) -> None:  # type: ignore[no-untyped-def]
    """The `TokenBucket` constructor fires exactly once per `build_toolbox`."""
    from audit_agents.primitives import token_bucket as tb_mod

    construction_count = 0
    real_init = tb_mod.TokenBucket.__init__

    def _spy(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal construction_count
        construction_count += 1
        return real_init(self, *args, **kwargs)

    with patch.object(tb_mod.TokenBucket, "__init__", _spy):
        _build(fake_settings)

    assert construction_count == 1, (
        f"build_toolbox should construct exactly one TokenBucket, got {construction_count}"
    )


def test_build_toolbox_rate_is_one_per_second(fake_settings) -> None:  # type: ignore[no-untyped-def]
    """DeQuienes ceiling is 1 r/s."""
    tb = _build(fake_settings)
    # `_gap` = 1/rate. 1 r/s → gap == 1.0.
    assert tb.dq_bucket._gap == pytest.approx(1.0), (
        f"DeQuienes bucket must be 1 r/s (gap=1.0), got gap={tb.dq_bucket._gap}"
    )
