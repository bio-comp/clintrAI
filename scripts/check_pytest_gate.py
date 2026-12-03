"""Fail-closed evaluator for pytest selection and JUnit XML qualification gates.

Verifies that deterministic and seeded-randomized offline pytest runs:
1. Executed the complete collected offline unit test population (rejecting
   narrowed selections, inherited PYTEST_ADDOPTS filtering, or zero-test runs);
2. Had zero skipped tests, zero failures, and zero collection/setup errors;
3. Executed the exact same set of test cases across deterministic and randomized runs;
4. Preserved the integration deselection boundary (all deselected tests belong to
   `tests/integration/`, with none deselected from `tests/unit/`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING
import xml.etree.ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class JUnitSummary:
    """Parsed test case summary from a pytest JUnit XML report."""

    total: int
    failures: int
    errors: int
    skipped: int
    cases: frozenset[tuple[str, str]]


def _int_attr(element: ET.Element, name: str) -> int:
    raw = element.get(name)
    return int(raw) if raw is not None else 0


def parse_junit_report(path: Path) -> JUnitSummary:
    """Parse a pytest JUnit XML report into a structured summary."""
    if not path.is_file():
        raise FileNotFoundError(f"pytest JUnit XML report not found: {path}")
    root = ET.parse(path).getroot()
    suites = (
        [root]
        if root.tag == "testsuite"
        else [el for el in root if el.tag == "testsuite"]
    )
    if not suites:
        raise ValueError(f"Unexpected JUnit root element: {root.tag}")

    failures = sum(_int_attr(suite, "failures") for suite in suites)
    errors = sum(_int_attr(suite, "errors") for suite in suites)
    skipped = sum(_int_attr(suite, "skipped") for suite in suites)

    cases: list[tuple[str, str]] = []
    for suite in suites:
        for case in suite.findall(".//testcase"):
            cases.append((case.get("classname", ""), case.get("name", "")))
            if case.find("failure") is not None:
                failures = max(failures, 1)
            if case.find("error") is not None:
                errors = max(errors, 1)
            if case.find("skipped") is not None:
                skipped = max(skipped, 1)

    total = max(len(cases), sum(_int_attr(suite, "tests") for suite in suites))
    return JUnitSummary(
        total=total,
        failures=failures,
        errors=errors,
        skipped=skipped,
        cases=frozenset(cases),
    )


def _collect_node_ids(marker_expr: str) -> list[str]:
    """Collect pytest node IDs under an isolated environment (PYTEST_ADDOPTS cleared)."""
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "-o",
        "addopts=",
        "-m",
        marker_expr,
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 5):
        raise RuntimeError(
            f"pytest collection failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}"
        )
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if "::" in line and line.strip().startswith("tests/")
    ]


def collect_expected_population() -> tuple[list[str], list[str]]:
    """Collect canonical offline and integration test node IDs."""
    offline = _collect_node_ids("not integration")
    integration = _collect_node_ids("integration")
    return offline, integration


def _validate_single_run(
    label: str, summary: JUnitSummary, expected_offline_count: int
) -> str | None:
    """Return a rejection reason if a single run violates the selection contract."""
    if summary.total == 0:
        return f"{label} run executed 0 tests"
    if summary.failures > 0:
        return f"{label} run recorded {summary.failures} failure(s)"
    if summary.errors > 0:
        return f"{label} run recorded {summary.errors} error(s)"
    if summary.skipped > 0:
        return f"{label} run recorded {summary.skipped} skipped test(s)"
    if summary.total != expected_offline_count:
        return (
            f"{label} run executed {summary.total} test(s), expected "
            f"{expected_offline_count} collected offline test(s)"
        )
    if len(summary.cases) != expected_offline_count:
        return (
            f"{label} run recorded {len(summary.cases)} unique test case(s), "
            f"expected {expected_offline_count}"
        )
    return None


def evaluate_junit_reports(
    deterministic_path: Path,
    randomized_path: Path,
    *,
    expected_offline_count: int,
    integration_nodes: Sequence[str] | None = None,
) -> tuple[bool, str]:
    """Evaluate deterministic and randomized JUnit reports against the selection contract."""
    if expected_offline_count < 1:
        return (
            False,
            f"expected offline test count must be >= 1, got {expected_offline_count}",
        )

    if integration_nodes is not None:
        non_integration = [
            node
            for node in integration_nodes
            if not node.startswith("tests/integration/")
        ]
        if non_integration:
            return (
                False,
                f"unexpected integration marker outside tests/integration/: {non_integration}",
            )

    try:
        det = parse_junit_report(deterministic_path)
        rand = parse_junit_report(randomized_path)
    except (FileNotFoundError, ValueError, ET.ParseError) as exc:
        return False, str(exc)

    for label, summary in (("deterministic", det), ("randomized", rand)):
        error = _validate_single_run(label, summary, expected_offline_count)
        if error is not None:
            return False, error

    if det.cases != rand.cases:
        only_det = sorted(det.cases - rand.cases)
        only_rand = sorted(rand.cases - det.cases)
        return (
            False,
            f"deterministic/randomized test population mismatch: "
            f"only_in_det={only_det[:5]}, only_in_rand={only_rand[:5]}",
        )

    deselected_count = len(integration_nodes) if integration_nodes is not None else 0
    return (
        True,
        f"verified {det.total} deterministic and {rand.total} randomized offline tests "
        f"(failures=0, errors=0, skipped=0, integration_deselected={deselected_count})",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate deterministic and randomized pytest JUnit XML reports."
    )
    parser.add_argument(
        "--deterministic",
        required=True,
        type=Path,
        help="Path to deterministic pytest JUnit XML report.",
    )
    parser.add_argument(
        "--randomized",
        required=True,
        type=Path,
        help="Path to randomized pytest JUnit XML report.",
    )
    args = parser.parse_args(argv)

    offline_nodes, integration_nodes = collect_expected_population()
    ok, message = evaluate_junit_reports(
        args.deterministic,
        args.randomized,
        expected_offline_count=len(offline_nodes),
        integration_nodes=integration_nodes,
    )
    if not ok:
        print(f"pytest gate: rejected: {message}", file=sys.stderr)
        return 1
    print(f"pytest gate: accepted: {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
