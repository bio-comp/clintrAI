"""Fail-closed evaluator binding pytest execution to the exact expected test population.

Establishes the canonical expected test population in a sanitized environment
(`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`, `PYTEST_ADDOPTS`/`PYTEST_PLUGINS`/
`PYTHONPATH`/`PYTHONSTARTUP` cleared, explicit required plugins only), then
verifies that deterministic and seeded-randomized offline pytest runs:
1. Executed the exact expected offline test identities (not merely matching counts);
2. Had zero skipped tests, zero failures, zero errors, and zero duplicate cases;
3. Covered the exact same test population across deterministic and randomized runs;
4. Preserved the integration deselection boundary (all integration-marked tests
   live under `tests/integration/`, no integration test leaks into offline runs,
   and optional selection receipts match expected selected/deselected node IDs
   with zero collection errors).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING
import xml.etree.ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Sequence

CONTROLLED_COLLECTION_PLUGINS: tuple[str, ...] = (
    "pytest_asyncio.plugin",
    "pytest_httpx",
    "hypothesis.extra.pytestplugin",
)

_STRIPPED_ENV_VARS: tuple[str, ...] = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTEST_CURRENT_TEST",
)


@dataclass(frozen=True)
class ExpectedPopulation:
    """Canonical collected pytest node IDs under controlled plugin configuration."""

    all_nodes: tuple[str, ...]
    offline_nodes: tuple[str, ...]
    integration_nodes: tuple[str, ...]


@dataclass(frozen=True)
class JUnitSummary:
    """Parsed test case summary from a pytest JUnit XML report."""

    total: int
    failures: int
    errors: int
    skipped: int
    case_list: tuple[tuple[str, str], ...]
    cases: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class SelectionReceipt:
    """Parsed selection receipt emitted by `scripts.pytest_selection_plugin`."""

    selected: tuple[str, ...]
    deselected: tuple[str, ...]
    collection_errors: tuple[str, ...]


def sanitized_pytest_env() -> dict[str, str]:
    """Return environment isolated from inherited pytest selection/plugin overrides."""
    env = {
        key: value for key, value in os.environ.items() if key not in _STRIPPED_ENV_VARS
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def nodeid_to_junit_case(nodeid: str) -> tuple[str, str]:
    """Convert a pytest node ID to its exact JUnit XML `(classname, name)` identity."""
    base, sep, param = nodeid.partition("[")
    parts = base.split("::")
    if len(parts) < 2:
        raise ValueError(f"Malformed pytest node ID: {nodeid!r}")
    module_path = parts[0].removesuffix(".py").replace("/", ".")
    classname = ".".join([module_path, *parts[1:-1]])
    name = f"{parts[-1]}{sep}{param}"
    return classname, name


def _int_attr(element: ET.Element, name: str) -> int:
    raw = element.get(name)
    return int(raw) if raw is not None else 0


def parse_junit_report(path: Path) -> JUnitSummary:
    """Parse a pytest JUnit XML report into a structured summary preserving duplicates."""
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
    case_tuple = tuple(cases)
    return JUnitSummary(
        total=total,
        failures=failures,
        errors=errors,
        skipped=skipped,
        case_list=case_tuple,
        cases=frozenset(case_tuple),
    )


def parse_selection_receipt(path: Path) -> SelectionReceipt:
    """Parse a JSON selection receipt written by `scripts.pytest_selection_plugin`."""
    if not path.is_file():
        raise FileNotFoundError(f"pytest selection receipt not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Malformed pytest selection receipt: {path}")
    for key in ("selected", "deselected", "collection_errors"):
        value = raw.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"Invalid {key!r} field in selection receipt: {path}")
    return SelectionReceipt(
        selected=tuple(raw["selected"]),
        deselected=tuple(raw["deselected"]),
        collection_errors=tuple(raw["collection_errors"]),
    )


def _collect_node_ids(
    marker_expr: str | None, *, cwd: Path | None = None
) -> tuple[str, ...]:
    """Collect pytest node IDs in a plugin-isolated, addopts-cleared environment."""
    env = sanitized_pytest_env()
    cmd: list[str] = [sys.executable, "-m", "pytest"]
    for plugin in CONTROLLED_COLLECTION_PLUGINS:
        cmd.extend(["-p", plugin])
    cmd.extend(["--collect-only", "-q", "-o", "addopts="])
    if marker_expr is not None:
        cmd.extend(["-m", marker_expr])
    cmd.append("tests")

    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode not in (0, 5):
        raise RuntimeError(
            f"pytest controlled collection failed ({proc.returncode}): "
            f"{proc.stdout}\n{proc.stderr}"
        )
    return tuple(
        line.strip()
        for line in proc.stdout.splitlines()
        if "::" in line and line.strip().startswith("tests/")
    )


def collect_expected_population(cwd: Path | None = None) -> ExpectedPopulation:
    """Collect canonical all, offline, and integration node IDs under controlled plugins."""
    all_nodes = _collect_node_ids(None, cwd=cwd)
    offline_nodes = _collect_node_ids("not integration", cwd=cwd)
    integration_nodes = _collect_node_ids("integration", cwd=cwd)
    return ExpectedPopulation(
        all_nodes=all_nodes,
        offline_nodes=offline_nodes,
        integration_nodes=integration_nodes,
    )


def _validate_partition_coverage(
    offline_set: set[str],
    integration_set: set[str],
    all_nodes: Sequence[str] | None,
) -> str | None:
    """Ensure offline and integration sets are disjoint and cover all collected tests."""
    overlap = sorted(offline_set & integration_set)
    if overlap:
        return f"overlap between offline and integration collections: {overlap[:5]}"
    if all_nodes is None:
        return None
    all_set = set(all_nodes)
    if len(all_set) != len(all_nodes):
        return "duplicate node IDs detected in unfiltered test collection"
    if (offline_set | integration_set) != all_set:
        missing = sorted(all_set - (offline_set | integration_set))
        return (
            "offline/integration partition does not cover unfiltered collection: "
            f"{missing[:5]}"
        )
    return None


def _validate_population_contract(
    expected_offline_nodes: Sequence[str],
    expected_integration_nodes: Sequence[str],
    all_nodes: Sequence[str] | None,
) -> tuple[frozenset[tuple[str, str]] | None, str | None]:
    """Validate reference collection invariants and build expected JUnit case identities."""
    if not expected_offline_nodes:
        return None, "expected offline test population must be non-empty"

    offline_set = set(expected_offline_nodes)
    integration_set = set(expected_integration_nodes)
    if len(offline_set) != len(expected_offline_nodes):
        return None, "duplicate node IDs detected in expected offline collection"
    if len(integration_set) != len(expected_integration_nodes):
        return None, "duplicate node IDs detected in expected integration collection"

    non_integration = sorted(
        n for n in integration_set if not n.startswith("tests/integration/")
    )
    if non_integration:
        return (
            None,
            f"unexpected integration marker outside tests/integration/: {non_integration}",
        )

    unmarked_integration = sorted(
        n for n in offline_set if n.startswith("tests/integration/")
    )
    if unmarked_integration:
        return (
            None,
            f"tests under tests/integration/ missing @pytest.mark.integration: {unmarked_integration}",
        )

    partition_err = _validate_partition_coverage(
        offline_set, integration_set, all_nodes
    )
    if partition_err is not None:
        return None, partition_err

    expected_cases_list = [nodeid_to_junit_case(n) for n in expected_offline_nodes]
    expected_cases = frozenset(expected_cases_list)
    if len(expected_cases) != len(expected_cases_list):
        return None, "JUnit identity collision in expected offline test collection"
    return expected_cases, None


def _validate_single_run(
    label: str,
    summary: JUnitSummary,
    expected_cases: frozenset[tuple[str, str]],
) -> str | None:
    """Return a rejection reason if a single run violates the exact-population contract."""
    if summary.total == 0:
        return f"{label} run executed 0 tests"
    if summary.failures > 0:
        return f"{label} run recorded {summary.failures} failure(s)"
    if summary.errors > 0:
        return f"{label} run recorded {summary.errors} error(s)"
    if summary.skipped > 0:
        return f"{label} run recorded {summary.skipped} skipped test(s)"
    if len(summary.case_list) != len(summary.cases):
        return (
            f"{label} run recorded duplicate test case identities "
            f"({len(summary.case_list)} entries, {len(summary.cases)} unique)"
        )
    if summary.total != len(summary.case_list):
        return (
            f"{label} run testsuite count ({summary.total}) disagrees with "
            f"recorded testcase count ({len(summary.case_list)})"
        )
    if summary.cases != expected_cases:
        missing = sorted(expected_cases - summary.cases)
        unexpected = sorted(summary.cases - expected_cases)
        return (
            f"{label} run test identities do not match expected offline population: "
            f"missing={len(missing)} {missing[:5]}, "
            f"unexpected={len(unexpected)} {unexpected[:5]}"
        )
    return None


def _validate_selection_receipt(
    label: str,
    receipt: SelectionReceipt,
    expected_offline_nodes: frozenset[str],
    expected_integration_nodes: frozenset[str],
) -> str | None:
    """Validate that an execution's recorded selected/deselected node IDs match expectations."""
    if receipt.collection_errors:
        return f"{label} receipt recorded collection errors: {list(receipt.collection_errors[:5])}"
    selected_set = frozenset(receipt.selected)
    deselected_set = frozenset(receipt.deselected)
    if len(selected_set) != len(receipt.selected):
        return f"{label} receipt recorded duplicate selected node IDs"
    if len(deselected_set) != len(receipt.deselected):
        return f"{label} receipt recorded duplicate deselected node IDs"
    if selected_set != expected_offline_nodes:
        missing = sorted(expected_offline_nodes - selected_set)
        extra = sorted(selected_set - expected_offline_nodes)
        return (
            f"{label} receipt selected identities mismatch: "
            f"missing={len(missing)} {missing[:5]}, unexpected={len(extra)} {extra[:5]}"
        )
    if deselected_set != expected_integration_nodes:
        missing = sorted(expected_integration_nodes - deselected_set)
        extra = sorted(deselected_set - expected_integration_nodes)
        return (
            f"{label} receipt deselected identities mismatch: "
            f"missing={len(missing)} {missing[:5]}, unexpected={len(extra)} {extra[:5]}"
        )
    return None


def evaluate_junit_reports(
    deterministic_path: Path,
    randomized_path: Path,
    *,
    expected_offline_nodes: Sequence[str],
    expected_integration_nodes: Sequence[str] = (),
    all_nodes: Sequence[str] | None = None,
    deterministic_receipt_path: Path | None = None,
    randomized_receipt_path: Path | None = None,
) -> tuple[bool, str]:
    """Evaluate deterministic and randomized JUnit reports against exact expected identities."""
    expected_cases, pop_error = _validate_population_contract(
        expected_offline_nodes,
        expected_integration_nodes,
        all_nodes,
    )
    if pop_error is not None or expected_cases is None:
        return False, pop_error or "invalid expected population"

    try:
        det = parse_junit_report(deterministic_path)
        rand = parse_junit_report(randomized_path)
    except (FileNotFoundError, ValueError, ET.ParseError) as exc:
        return False, str(exc)

    for label, summary in (("deterministic", det), ("randomized", rand)):
        error = _validate_single_run(label, summary, expected_cases)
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

    expected_offline_set = frozenset(expected_offline_nodes)
    expected_integration_set = frozenset(expected_integration_nodes)
    receipts_checked = 0
    for label, receipt_path in (
        ("deterministic", deterministic_receipt_path),
        ("randomized", randomized_receipt_path),
    ):
        if receipt_path is None:
            continue
        try:
            receipt = parse_selection_receipt(receipt_path)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            return False, str(exc)
        receipt_err = _validate_selection_receipt(
            label, receipt, expected_offline_set, expected_integration_set
        )
        if receipt_err is not None:
            return False, receipt_err
        receipts_checked += 1

    receipt_note = f", receipts_verified={receipts_checked}" if receipts_checked else ""
    return (
        True,
        f"verified exact population: {det.total} deterministic and {rand.total} randomized "
        f"offline tests (failures=0, errors=0, skipped=0, "
        f"integration_deselected={len(expected_integration_set)}{receipt_note})",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate deterministic and randomized pytest JUnit XML reports against exact expected identities."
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
    parser.add_argument(
        "--det-receipt",
        type=Path,
        default=None,
        help="Optional path to deterministic selection receipt JSON.",
    )
    parser.add_argument(
        "--rand-receipt",
        type=Path,
        default=None,
        help="Optional path to randomized selection receipt JSON.",
    )
    args = parser.parse_args(argv)

    population = collect_expected_population()
    ok, message = evaluate_junit_reports(
        args.deterministic,
        args.randomized,
        expected_offline_nodes=population.offline_nodes,
        expected_integration_nodes=population.integration_nodes,
        all_nodes=population.all_nodes,
        deterministic_receipt_path=args.det_receipt,
        randomized_receipt_path=args.rand_receipt,
    )
    if not ok:
        print(f"pytest gate: rejected: {message}", file=sys.stderr)
        return 1
    print(f"pytest gate: accepted: {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
