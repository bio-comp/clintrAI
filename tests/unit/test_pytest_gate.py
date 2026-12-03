"""Positive and negative controls for `scripts/check_pytest_gate.py`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from scripts.check_pytest_gate import (
    evaluate_junit_reports,
    nodeid_to_junit_case,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _write_receipt(
    path: Path,
    *,
    selected: list[str],
    deselected: list[str],
    collection_errors: list[str] | None = None,
) -> Path:
    path.write_text(
        json.dumps(
            {
                "selected": selected,
                "deselected": deselected,
                "collection_errors": collection_errors or [],
                "exitstatus": 0,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_pytest_gate_accepts_complete_matching_runs(tmp_path: Path) -> None:
    expected_offline = [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_b.py::TestSuite::test_two[param::a]",
    ]
    expected_integ = ["tests/integration/api/test_stats.py::test_live"]
    cases: list[tuple[str, str, str | None]] = [
        (*nodeid_to_junit_case(node), None) for node in expected_offline
    ]
    det = _write_junit(tmp_path / "det.xml", cases)
    rand = _write_junit(tmp_path / "rand.xml", list(reversed(cases)))
    det_rec = _write_receipt(
        tmp_path / "det.json", selected=expected_offline, deselected=expected_integ
    )
    rand_rec = _write_receipt(
        tmp_path / "rand.json",
        selected=list(reversed(expected_offline)),
        deselected=expected_integ,
    )

    ok, msg = evaluate_junit_reports(
        det,
        rand,
        expected_offline_nodes=expected_offline,
        expected_integration_nodes=expected_integ,
        all_nodes=[*expected_offline, *expected_integ],
        deterministic_receipt_path=det_rec,
        randomized_receipt_path=rand_rec,
    )
    assert ok, msg
    assert "verified exact population: 2 deterministic and 2 randomized" in msg
    assert "receipts_verified=2" in msg


def test_pytest_gate_rejects_unrelated_test_identities_with_matching_count(
    tmp_path: Path,
) -> None:
    """R2-04 negative control 1: matching counts of unrelated test identities must fail."""
    expected_offline = [f"tests/unit/test_real.py::test_real_{i}" for i in range(5)]
    fake_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_fake", f"test_fake_{i}", None) for i in range(5)
    ]
    det = _write_junit(tmp_path / "det.xml", fake_cases)
    rand = _write_junit(tmp_path / "rand.xml", fake_cases)

    ok, msg = evaluate_junit_reports(
        det,
        rand,
        expected_offline_nodes=expected_offline,
    )
    assert not ok
    assert "do not match expected offline population" in msg
    assert "missing=5" in msg
    assert "unexpected=5" in msg


def test_pytest_gate_rejects_duplicate_and_narrowed_and_skipped_reports(
    tmp_path: Path,
) -> None:
    expected_offline = [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_b.py::test_two",
    ]
    dup_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None),
        ("tests.unit.test_a", "test_one", None),
    ]
    det_dup = _write_junit(tmp_path / "det_dup.xml", dup_cases)
    ok_dup, msg_dup = evaluate_junit_reports(
        det_dup, det_dup, expected_offline_nodes=expected_offline
    )
    assert not ok_dup
    assert "duplicate" in msg_dup

    narrow_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None)
    ]
    det_narrow = _write_junit(tmp_path / "det_narrow.xml", narrow_cases)
    ok_narrow, msg_narrow = evaluate_junit_reports(
        det_narrow, det_narrow, expected_offline_nodes=expected_offline
    )
    assert not ok_narrow
    assert "missing=1" in msg_narrow

    skip_cases: list[tuple[str, str, str | None]] = [
        ("tests.unit.test_a", "test_one", None),
        ("tests.unit.test_b", "test_two", "skipped"),
    ]
    det_skip = _write_junit(tmp_path / "det_skip.xml", skip_cases)
    ok_skip, msg_skip = evaluate_junit_reports(
        det_skip, det_skip, expected_offline_nodes=expected_offline
    )
    assert not ok_skip
    assert "skipped" in msg_skip


def test_pytest_gate_rejects_receipt_deselection_and_collection_errors(
    tmp_path: Path,
) -> None:
    expected_offline = [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_b.py::test_two",
    ]
    expected_integ = ["tests/integration/api/test_stats.py::test_live"]
    cases: list[tuple[str, str, str | None]] = [
        (*nodeid_to_junit_case(n), None) for n in expected_offline
    ]
    det = _write_junit(tmp_path / "det.xml", cases)
    rand = _write_junit(tmp_path / "rand.xml", cases)

    bad_deselect_receipt = _write_receipt(
        tmp_path / "bad_desel.json",
        selected=expected_offline,
        deselected=[*expected_integ, "tests/unit/test_extra.py::test_omitted"],
    )
    good_receipt = _write_receipt(
        tmp_path / "good.json", selected=expected_offline, deselected=expected_integ
    )
    ok, msg = evaluate_junit_reports(
        det,
        rand,
        expected_offline_nodes=expected_offline,
        expected_integration_nodes=expected_integ,
        deterministic_receipt_path=bad_deselect_receipt,
        randomized_receipt_path=good_receipt,
    )
    assert not ok
    assert "deselected identities mismatch" in msg

    err_receipt = _write_receipt(
        tmp_path / "err.json",
        selected=expected_offline,
        deselected=expected_integ,
        collection_errors=["tests/unit/test_broken.py"],
    )
    ok2, msg2 = evaluate_junit_reports(
        det,
        rand,
        expected_offline_nodes=expected_offline,
        expected_integration_nodes=expected_integ,
        deterministic_receipt_path=err_receipt,
        randomized_receipt_path=good_receipt,
    )
    assert not ok2
    assert "collection errors" in msg2


def test_pytest_gate_rejects_failure_or_boundary_marker_violation(
    tmp_path: Path,
) -> None:
    expected_offline = ["tests/unit/test_a.py::test_one"]
    det_ok = _write_junit(
        tmp_path / "det_ok.xml", [("tests.unit.test_a", "test_one", None)]
    )
    rand_fail = _write_junit(
        tmp_path / "rand_fail.xml", [("tests.unit.test_a", "test_one", "failure")]
    )

    ok, msg = evaluate_junit_reports(
        det_ok, rand_fail, expected_offline_nodes=expected_offline
    )
    assert not ok
    assert "failure" in msg

    ok2, msg2 = evaluate_junit_reports(
        det_ok,
        det_ok,
        expected_offline_nodes=expected_offline,
        expected_integration_nodes=[
            "tests/unit/test_accidental.py::test_marked_integration"
        ],
    )
    assert not ok2
    assert "outside tests/integration/" in msg2


def test_pytest_gate_cli_resists_inherited_plugin_deselection(tmp_path: Path) -> None:
    """R2-04 negative control 2: inherited plugin deselecting a unit test must be rejected."""
    plugin_path = tmp_path / "rogue_selection_plugin.py"
    plugin_path.write_text(
        "def pytest_collection_modifyitems(config, items):\n"
        "    omitted = [\n"
        "        i for i in items\n"
        "        if i.nodeid.endswith('::test_pytest_gate_accepts_complete_matching_runs')\n"
        "    ]\n"
        "    if omitted:\n"
        "        items[:] = [i for i in items if i not in omitted]\n"
        "        config.hook.pytest_deselected(items=omitted)\n",
        encoding="utf-8",
    )

    poisoned_env = dict(os.environ)
    poisoned_env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    poisoned_env["PYTHONPATH"] = str(tmp_path)
    poisoned_env["PYTEST_PLUGINS"] = "rogue_selection_plugin"

    # Simulate a poisoned report missing one unit test while the rogue plugin
    # remains set in the environment passed to `scripts/check_pytest_gate.py`.
    poisoned_collect = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            "-m",
            "not integration",
            "tests",
        ],
        cwd=str(_REPO_ROOT),
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=True,
    )
    poisoned_nodes = [
        line.strip()
        for line in poisoned_collect.stdout.splitlines()
        if "::" in line and line.strip().startswith("tests/")
    ]
    assert not any(
        node.endswith("::test_pytest_gate_accepts_complete_matching_runs")
        for node in poisoned_nodes
    ), "Control setup failed: rogue plugin did not deselect target unit test"

    poisoned_cases: list[tuple[str, str, str | None]] = [
        (*nodeid_to_junit_case(node), None) for node in poisoned_nodes
    ]
    det_xml = _write_junit(tmp_path / "poisoned_det.xml", poisoned_cases)
    rand_xml = _write_junit(tmp_path / "poisoned_rand.xml", poisoned_cases)

    gate_proc = subprocess.run(
        [
            sys.executable,
            "scripts/check_pytest_gate.py",
            "--deterministic",
            str(det_xml),
            "--randomized",
            str(rand_xml),
        ],
        cwd=str(_REPO_ROOT),
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gate_proc.returncode == 1, gate_proc.stdout + gate_proc.stderr
    assert "test_pytest_gate_accepts_complete_matching_runs" in gate_proc.stderr
