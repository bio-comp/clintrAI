"""Positive and negative controls for `scripts/check_pytest_gate.py`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scripts.check_pytest_gate import evaluate_junit_reports

if TYPE_CHECKING:
    from pathlib import Path


def _write_junit(
    path: Path,
    cases: list[tuple[str, str, str | None]],
) -> Path:
    """Write a minimal valid JUnit XML file where status is None|'skipped'|'failure'|'error'."""
    failures = sum(1 for _, _, status in cases if status == "failure")
    errors = sum(1 for _, _, status in cases if status == "error")
    skipped = sum(1 for _, _, status in cases if status == "skipped")
    body_lines = [
        f'<testsuite name="pytest" tests="{len(cases)}" failures="{failures}" '
        f'errors="{errors}" skipped="{skipped}">'
    ]
    for cls, name, status in cases:
        if status is None:
            body_lines.append(f'  <testcase classname="{cls}" name="{name}" />')
        else:
            body_lines.append(
                f'  <testcase classname="{cls}" name="{name}"><{status} message="{status}" /></testcase>'
            )
    body_lines.append("</testsuite>")
    path.write_text("\n".join(body_lines), encoding="utf-8")
    return path


def test_pytest_gate_accepts_complete_matching_runs(tmp_path: Path) -> None:
    cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None),
        ("tests.unit.test_b", "test_two", None),
    ]
    det = _write_junit(tmp_path / "det.xml", cases)
    rand = _write_junit(tmp_path / "rand.xml", list(reversed(cases)))

    ok, msg = evaluate_junit_reports(
        det,
        rand,
        expected_offline_count=2,
        integration_nodes=["tests/integration/api/test_stats.py::test_live"],
    )
    assert ok, msg
    assert "verified 2 deterministic and 2 randomized" in msg


def test_pytest_gate_rejects_narrowed_one_test_report(tmp_path: Path) -> None:
    det = _write_junit(tmp_path / "det.xml", [("tests.unit.test_a", "test_one", None)])
    rand = _write_junit(
        tmp_path / "rand.xml", [("tests.unit.test_a", "test_one", None)]
    )

    ok, msg = evaluate_junit_reports(det, rand, expected_offline_count=5)
    assert not ok
    assert "expected 5" in msg


def test_pytest_gate_rejects_report_with_any_skipped_test(tmp_path: Path) -> None:
    cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None),
        ("tests.unit.test_b", "test_two", "skipped"),
    ]
    det = _write_junit(tmp_path / "det.xml", cases)
    rand = _write_junit(tmp_path / "rand.xml", cases)

    ok, msg = evaluate_junit_reports(det, rand, expected_offline_count=2)
    assert not ok
    assert "skipped" in msg


def test_pytest_gate_rejects_population_mismatch_between_runs(tmp_path: Path) -> None:
    det = _write_junit(
        tmp_path / "det.xml",
        [
            ("tests.unit.test_a", "test_one", None),
            ("tests.unit.test_b", "test_two", None),
        ],
    )
    rand = _write_junit(
        tmp_path / "rand.xml",
        [
            ("tests.unit.test_a", "test_one", None),
            ("tests.unit.test_c", "test_three", None),
        ],
    )

    ok, msg = evaluate_junit_reports(det, rand, expected_offline_count=2)
    assert not ok
    assert "mismatch" in msg


def test_pytest_gate_rejects_failure_or_error_or_unit_integration_marker(
    tmp_path: Path,
) -> None:
    ok_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None)
    ]
    fail_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", "failure")
    ]
    det_ok = _write_junit(tmp_path / "det_ok.xml", ok_cases)
    rand_fail = _write_junit(tmp_path / "rand_fail.xml", fail_cases)

    ok, msg = evaluate_junit_reports(det_ok, rand_fail, expected_offline_count=1)
    assert not ok
    assert "failure" in msg

    ok2, msg2 = evaluate_junit_reports(
        det_ok,
        det_ok,
        expected_offline_count=1,
        integration_nodes=["tests/unit/test_accidental.py::test_marked_integration"],
    )
    assert not ok2
    assert "outside tests/integration/" in msg2
