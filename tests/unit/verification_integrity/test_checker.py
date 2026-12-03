"""Self-tests and adversarial controls for `scripts/check_verification_integrity.py`."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Literal

import pytest

from scripts.check_verification_integrity import (
    ApprovedException,
    check_repository,
    check_source,
    load_policy,
    main,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("snippet", "expected_code", "expected_surface"),
    [
        (
            'from unittest.mock import patch\nwith patch("clintrai.analytics.retrieval.hybrid_retrieve"):\n    pass\n',
            "VI001",
            "hybrid-retrieval",
        ),
        (
            'from unittest.mock import patch\nwith patch(target="clintrai.processing.documents._persist_raw_artifact"):\n    pass\n',
            "VI001",
            "document-provenance",
        ),
        (
            'from clintrai.processing import documents as docs\ndef test_bad(monkeypatch: object) -> None:\n    monkeypatch.setattr(docs, "_persist_raw_artifact", lambda *a: None)\n',
            "VI001",
            "document-provenance",
        ),
        (
            'from clintrai.metaflow import harmonization\ndef test_alias(monkeypatch: object) -> None:\n    monkeypatch.setattr(harmonization, "finalize_and_enforce_schema", lambda df: df)\n',
            "VI001",
            "harmonization-and-schema",
        ),
        (
            "import clintrai.analytics.marts as marts\nmarts.export_analytics_marts = lambda *a, **kw: {}\n",
            "VI002",
            "analytics-marts",
        ),
        (
            'from clintrai.analytics import retrieval\ndef test_spy_override(mocker: object) -> None:\n    spy = mocker.spy(retrieval, "hybrid_retrieve")\n    spy.return_value = []\n',
            "VI001",
            "hybrid-retrieval",
        ),
        (
            'from unittest.mock import patch\nwith patch("clintrai.analytics.hybrid_retrieve"):\n    pass\n',
            "VI001",
            "hybrid-retrieval",
        ),
        (
            'from unittest.mock import patch\nwith patch("clintrai.analytics.export_analytics_marts"):\n    pass\n',
            "VI001",
            "analytics-marts",
        ),
        (
            'from unittest.mock import patch\nwith patch("clintrai.processing.process_document_downloads"):\n    pass\n',
            "VI001",
            "document-provenance",
        ),
    ],
    ids=[
        "positional-patch",
        "keyword-patch",
        "aliased-monkeypatch-setattr",
        "reimported-alias",
        "direct-assignment",
        "spy-return-value-override",
        "public-reexport-hybrid-retrieve",
        "public-reexport-export-analytics-marts",
        "public-reexport-process-document-downloads",
    ],
)
def test_prohibited_replacements_are_rejected(
    snippet: str, expected_code: str, expected_surface: str
) -> None:
    policy = load_policy()
    findings = check_source(snippet, path="tests/unit/test_bad.py", policy=policy)
    errors = [f for f in findings if f.severity == "ERROR"]
    assert len(errors) == 1
    assert errors[0].code == expected_code
    assert errors[0].surface_id == expected_surface
    formatted = errors[0].format()
    assert f"Protected surface: {expected_surface}" in formatted
    assert "Safe alternatives:" in formatted


@pytest.mark.parametrize(
    "snippet",
    [
        (
            "from clintrai.processing import documents as docs\n"
            'def test_http_seam(monkeypatch: object) -> None:\n    monkeypatch.setattr(docs, "create_httpx_client", lambda: None)\n'
        ),
        (
            "from clintrai.analytics import retrieval\n"
            'def test_spy_observation(mocker: object) -> None:\n    spy = mocker.spy(retrieval, "hybrid_retrieve")\n    assert spy is not None\n'
        ),
        (
            'def test_env_seam(monkeypatch: object) -> None:\n    monkeypatch.setenv("CLINTRAI_ENVIRONMENT", "testing")\n'
        ),
        (
            # Same-name false-positive control: unrelated module with same function name.
            'from unittest.mock import patch\nwith patch("other_pkg.retrieval.hybrid_retrieve"):\n    pass\n'
        ),
    ],
    ids=[
        "permitted-http-seam",
        "legitimate-spy",
        "env-seam",
        "same-name-false-positive",
    ],
)
def test_legitimate_and_false_positive_fixtures_are_allowed(snippet: str) -> None:
    policy = load_policy()
    assert check_source(snippet, path="tests/unit/test_ok.py", policy=policy) == []


def test_dynamic_targets_and_helper_indirection_controls() -> None:
    policy = load_policy()
    snippet = """
from unittest.mock import patch
from clintrai.analytics import retrieval

def apply_patch(mocker: object, target: str) -> None:
    mocker.patch(target, return_value=None)

def test_dynamic(mocker: object, target_name: str) -> None:
    with patch(target_name):
        pass
    setattr(retrieval, "".join(["hybrid", "_retrieve"]), lambda *a: [])
    apply_patch(mocker, target_name)
    apply_patch(mocker, "clintrai.analytics.retrieval.hybrid_retrieve")
"""
    findings = check_source(snippet, path="tests/unit/test_dyn.py", policy=policy)
    warnings = [f for f in findings if f.severity == "WARNING"]
    errors = [f for f in findings if f.severity == "ERROR"]
    assert len(warnings) == 3
    assert {w.code for w in warnings} == {"VI101", "VI102"}
    assert "does not claim that this replacement is safe" in warnings[0].format()
    assert len(errors) == 1
    assert errors[0].code == "VI001"
    assert errors[0].surface_id == "hybrid-retrieval"


def test_forwarding_helper_follows_actual_target_parameter_position_and_keyword() -> (
    None
):
    """Helpers whose protected target is a non-first or keyword parameter must be caught."""
    policy = load_policy()
    snippet = """
def patch_with_label(mocker: object, label: str, target: str) -> None:
    mocker.patch(target, return_value=None)

def test_helper_positions(mocker: object, dynamic_target: str) -> None:
    patch_with_label(mocker, "benign-first-string", "clintrai.analytics.retrieval.hybrid_retrieve")
    patch_with_label(mocker, label="benign", target="clintrai.analytics.hybrid_retrieve")
    patch_with_label(mocker, "benign-first-string", dynamic_target)
    patch_with_label(mocker, "benign-first-string", "clintrai.processing.documents.create_httpx_client")
"""
    findings = check_source(snippet, path="tests/unit/test_helper.py", policy=policy)
    errors = [f for f in findings if f.severity == "ERROR"]
    warnings = [f for f in findings if f.severity == "WARNING"]

    assert len(errors) == 2
    assert all(e.code == "VI001" and e.surface_id == "hybrid-retrieval" for e in errors)
    assert len(warnings) == 1
    assert warnings[0].code == "VI102"


@pytest.mark.parametrize(
    ("mode", "expected_severity", "expected_count"),
    [("ignore", None, 0), ("error", "ERROR", 1)],
)
def test_unknown_pattern_policy_controls_dynamic_findings(
    mode: Literal["warn", "ignore", "error"],
    expected_severity: str | None,
    expected_count: int,
) -> None:
    base_policy = load_policy()
    checker_policy = base_policy.static_checker.policy.model_copy(
        update={"unknown_pattern": mode}
    )
    policy = base_policy.model_copy(
        update={
            "static_checker": base_policy.static_checker.model_copy(
                update={"policy": checker_policy}
            )
        }
    )
    snippet = (
        "from unittest.mock import patch\n"
        "def test_dyn(name: str) -> None:\n    with patch(name):\n        pass\n"
    )
    findings = check_source(snippet, path="tests/unit/test_dyn.py", policy=policy)
    assert len(findings) == expected_count
    if findings:
        assert findings[0].severity == expected_severity
        assert findings[0].code == "VI101"


def test_approved_exceptions_respect_path_and_expiry() -> None:
    base_policy = load_policy()
    snippet = 'mocker.patch("clintrai.analytics.retrieval.hybrid_retrieve")'

    active_policy = base_policy.model_copy(
        update={
            "approved_exceptions": (
                ApprovedException(
                    path="tests/unit/test_special.py",
                    target="clintrai.analytics.retrieval.hybrid_retrieve",
                    rationale="Testing caller error handling.",
                    tracking_issue="#33",
                    expires=date.today() + timedelta(days=30),
                ),
            )
        }
    )
    assert (
        check_source(snippet, path="tests/unit/test_special.py", policy=active_policy)
        == []
    )
    assert (
        len(
            check_source(snippet, path="tests/unit/test_other.py", policy=active_policy)
        )
        == 1
    )

    expired_policy = base_policy.model_copy(
        update={
            "approved_exceptions": (
                ApprovedException(
                    path="tests/unit/test_special.py",
                    target="clintrai.analytics.retrieval.hybrid_retrieve",
                    rationale="Expired exception.",
                    expires=date.today() - timedelta(days=1),
                ),
            )
        }
    )
    assert (
        len(
            check_source(
                snippet, path="tests/unit/test_special.py", policy=expired_policy
            )
        )
        == 1
    )


def test_checker_mutation_control() -> None:
    policy = load_policy()
    prohibited = (
        "from clintrai.analytics import retrieval as r\n"
        'def test_bad(monkeypatch: object) -> None:\n    monkeypatch.setattr(r, "hybrid_retrieve", lambda *a: [])\n'
    )
    assert check_source(prohibited, path="tests/unit/test_bad.py", policy=policy) != []

    weakened_surfaces = tuple(
        s for s in policy.protected_surfaces if s.id != "hybrid-retrieval"
    )
    weakened_policy = policy.model_copy(
        update={"protected_surfaces": weakened_surfaces}
    )
    assert (
        check_source(prohibited, path="tests/unit/test_bad.py", policy=weakened_policy)
        == []
    )

    no_alias_policy = policy.model_copy(
        update={
            "static_checker": policy.static_checker.model_copy(
                update={"resolve_import_aliases": False}
            )
        }
    )
    assert (
        check_source(prohibited, path="tests/unit/test_bad.py", policy=no_alias_policy)
        == []
    )


def test_repository_and_cli_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    findings = check_repository()
    errors = [f for f in findings if f.severity == "ERROR"]
    assert errors == []

    good_file = tmp_path / "test_good.py"
    good_file.write_text(
        'from clintrai.processing import documents\nmonkeypatch.setattr(documents, "create_httpx_client", lambda: None)\n',
        encoding="utf-8",
    )
    assert main([str(good_file)]) == 0
    assert "0 errors" in capsys.readouterr().out

    bad_file = tmp_path / "test_bad.py"
    bad_file.write_text(
        'from unittest.mock import patch\nwith patch("clintrai.analytics.marts.export_analytics_marts"):\n    pass\n',
        encoding="utf-8",
    )
    assert main([str(bad_file)]) == 1
    assert "ERROR VI001" in capsys.readouterr().out
