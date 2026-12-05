"""Minimal pytest plugin recording exact selected, deselected, and errored node IDs.

Loaded explicitly via `-p scripts.pytest_selection_plugin --selection-receipt=<path>`
under `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` so `scripts/check_pytest_gate.py` can
verify exact selected and deselected identities from each qualification run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_RECEIPT_KEY = pytest.StashKey[dict[str, Any]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--selection-receipt",
        action="store",
        default=None,
        help="Write JSON receipt of selected, deselected, and errored pytest node IDs.",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_RECEIPT_KEY] = {
        "selected": [],
        "deselected": [],
        "collection_errors": [],
    }


def pytest_deselected(items: list[pytest.Item]) -> None:
    if not items:
        return
    receipt = items[0].config.stash[_RECEIPT_KEY]
    deselected: list[str] = receipt["deselected"]
    deselected.extend(item.nodeid for item in items)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    receipt = config.stash[_RECEIPT_KEY]
    receipt["selected"] = [item.nodeid for item in items]


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed and hasattr(report, "nodeid"):
        # Stash is attached via session finish if available; also keep on nodeid list.
        _PENDING_COLLECTION_ERRORS.append(str(report.nodeid))


_PENDING_COLLECTION_ERRORS: list[str] = []


def pytest_sessionstart(session: pytest.Session) -> None:
    _ = session
    _PENDING_COLLECTION_ERRORS.clear()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    raw_path = session.config.getoption("--selection-receipt")
    if not raw_path:
        return
    stored = session.config.stash[_RECEIPT_KEY]
    receipt = dict(stored)
    receipt["collection_errors"] = list(_PENDING_COLLECTION_ERRORS)
    receipt["exitstatus"] = int(exitstatus)
    out_path = Path(str(raw_path))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
