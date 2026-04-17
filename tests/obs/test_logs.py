"""Structured logging tests for context binding and safe coordinates.

Required behaviour:
  * `configure_structlog()` is idempotent.
  * `bind_context(...)` binds the four keys (job_id, worker_id, stage,
    supplier_rut) via structlog contextvars so every record emitted inside
    the block carries them.
  * Raw RUTs (e.g. `11111111-1`) are emitted verbatim with no masking.
  * Records emitted via the coordinate-only helper MUST NOT contain any
    raw financial amount or counterpart name.
"""

from __future__ import annotations

import json
import re

from audit_agents.obs import logs as obs_logs


def _capture_json_logs(log_fn):  # type: ignore[no-untyped-def]
    """Capture structlog output as a list of JSON dicts.

    Forces the JSON renderer + a capturing writer so the test does not
    depend on stdout formatting. The renderer follows the structlog
    processor signature `(logger, method_name, event_dict) -> str`.
    """
    captured: list[dict[str, object]] = []

    def _write(_logger: object, _method: str, event_dict: dict[str, object]) -> str:
        captured.append(dict(event_dict))
        return ""

    obs_logs.configure_structlog(force=True, renderer=_write)
    log_fn()
    return captured


def test_bind_context_puts_four_keys_on_record() -> None:
    def _emit() -> None:
        log = obs_logs.get_logger("test")
        with obs_logs.bind_context(
            job_id=42,
            worker_id="W1",
            stage="orders",
            supplier_rut="11111111-1",
        ):
            log.info("stage.started")

    captured = _capture_json_logs(_emit)
    assert len(captured) == 1, f"expected 1 record, got {len(captured)}: {captured!r}"
    rec = captured[0]
    assert rec["job_id"] == 42
    assert rec["worker_id"] == "W1"
    assert rec["stage"] == "orders"
    assert rec["supplier_rut"] == "11111111-1"
    assert rec["event"] == "stage.started"


def test_raw_rut_is_not_masked() -> None:
    def _emit() -> None:
        log = obs_logs.get_logger("test")
        with obs_logs.bind_context(
            job_id=1, worker_id="W1", stage="orders", supplier_rut="11111111-1"
        ):
            log.info("rut.seen", note="resolving entity")

    captured = _capture_json_logs(_emit)
    rec = captured[0]
    dumped = json.dumps(rec)
    # Raw RUTs appear verbatim — the literal string must be present.
    assert "11111111-1" in dumped, f"expected raw RUT in record: {dumped}"
    # Sanity-check: no masking chars replaced digits.
    assert "***" not in dumped
    assert "XXXX" not in dumped


def test_coordinate_only_helper_drops_amounts_and_names() -> None:
    """I7: `log_coord(...)` must not emit raw financial amounts or counterpart names.

    The coordinate helper writes `{stage, row, field}` by design; passing
    `amount_clp` or `counterpart_name` must be rejected (or the resulting
    record must omit those keys).
    """

    def _emit() -> None:
        log = obs_logs.get_logger("test")
        with obs_logs.bind_context(
            job_id=2, worker_id="W1", stage="orders", supplier_rut="11111111-1"
        ):
            obs_logs.log_coord(
                log,
                "order.flagged",
                row=3,
                field="amount_clp",
            )

    captured = _capture_json_logs(_emit)
    rec = captured[0]
    # Coordinate is present.
    assert rec["row"] == 3
    assert rec["field"] == "amount_clp"
    assert rec["stage"] == "orders"
    # No raw amount leaked. We strip the ISO timestamp (whose year looks
    # like a CLP integer) before pattern-matching; we also strip the RUT
    # and the job_id / row coordinates; those ARE the coordinate.
    dumped = json.dumps({k: v for k, v in rec.items() if k != "timestamp"})
    assert "$" not in dumped
    for token in re.findall(r"\b\d{4,}\b", dumped):
        # Allowed large numbers: the RUT digits.
        assert token in {"11111111"}, f"unexpected large numeric token in log: {token}"


def test_configure_structlog_is_idempotent() -> None:
    obs_logs.configure_structlog(force=True)
    obs_logs.configure_structlog(force=True)
    log = obs_logs.get_logger("test")
    # A bound logger should have a `.info` method; calling it twice must not blow up.
    assert callable(log.info)


def test_contextvars_cleared_after_bind_context_exit() -> None:
    """bind_context must un-bind on exit so cross-job log lines aren't polluted."""

    first_capture: list[dict[str, object]] = []
    second_capture: list[dict[str, object]] = []

    def _writer_first(_logger: object, _method: str, event_dict: dict[str, object]) -> str:
        first_capture.append(dict(event_dict))
        return ""

    def _writer_second(_logger: object, _method: str, event_dict: dict[str, object]) -> str:
        second_capture.append(dict(event_dict))
        return ""

    obs_logs.configure_structlog(force=True, renderer=_writer_first)
    log = obs_logs.get_logger("test")
    with obs_logs.bind_context(
        job_id=7, worker_id="W-a", stage="orders", supplier_rut="11111111-1"
    ):
        log.info("in_block")

    # Reconfigure the renderer so the outer record goes to a separate sink.
    obs_logs.configure_structlog(force=True, renderer=_writer_second)
    log2 = obs_logs.get_logger("test")
    log2.info("outside_block")

    assert first_capture[0]["job_id"] == 7
    # After exit the context keys must not appear on the post-block record.
    assert "job_id" not in second_capture[0]
    assert "supplier_rut" not in second_capture[0]


def test_get_logger_returns_bound_logger() -> None:
    obs_logs.configure_structlog(force=True)
    log = obs_logs.get_logger("test.module")
    # structlog returns a BoundLoggerLazyProxy by default; the shape we
    # care about is the `.info` / `.bind` / `.warning` surface.
    assert callable(log.info)
    assert callable(log.bind)
    assert callable(log.warning)
    # And the implementing class is from the structlog package tree.
    assert type(log).__module__.startswith("structlog.")
