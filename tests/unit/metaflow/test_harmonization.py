"""Fixture-based harmonization tests across all strategies and input shapes."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import Any

import polars as pl
import pytest

from clintrai.metaflow.harmonization import (
    OverlapInput,
    analyze_overlap,
    create_shards,
    harmonize_data,
)
from clintrai.models.types import DataSource, DeduplicationStrategy
from clintrai.processing.schema import (
    EMBEDDING_TEXT_COLUMNS,
    NLP_TEXT_COLUMNS,
    OUTPUT_SCHEMA,
)
from clintrai.processing.strategies import apply_merge_coalescing

_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "studies"
_TITLE_ONLY_FIXTURE = _FIXTURES_DIR / "NCT99990001.json"

_ALL_STRATEGIES = (
    DeduplicationStrategy.JSON_PRIORITY,
    DeduplicationStrategy.CSV_PRIORITY,
    DeduplicationStrategy.MERGE_ALL,
)


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    headers = [
        "NCT Number",
        "Study Title",
        "Study Status",
        "Study Type",
        "Study Results",
        "Brief Summary",
        "Conditions",
        "Interventions",
        "Sex",
        "Enrollment",
    ]
    lines = [",".join(headers)]
    for row in rows:
        lines.append(",".join(row.get(col, "") for col in headers))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_json_study(
    json_dir: Path,
    *,
    nct_id: str,
    official_title: str,
    brief_title: str,
    status: str = "RECRUITING",
    study_type: str = "INTERVENTIONAL",
    conditions: list[str] | None = None,
    interventions: list[str] | None = None,
    enrollment: int = 200,
    has_results: bool = True,
) -> None:
    payload: dict[str, Any] = {
        "protocolSection": {
            "identificationModule": {
                "nctId": nct_id,
                "officialTitle": official_title,
                "briefTitle": brief_title,
            },
            "statusModule": {"overallStatus": status},
            "descriptionModule": {
                "briefSummary": f"JSON summary for {nct_id}",
                "detailedDescription": f"Detailed protocol for {nct_id}",
            },
            "conditionsModule": {"conditions": conditions or ["Lung Cancer"]},
            "designModule": {
                "studyType": study_type,
                "enrollmentInfo": {"count": enrollment, "type": "ACTUAL"},
            },
            "armsInterventionsModule": {
                "interventions": [
                    {"type": "DRUG", "name": name}
                    for name in (interventions or ["Osimertinib"])
                ]
            },
            "eligibilityModule": {"sex": "ALL"},
        },
        "derivedSection": {
            "conditionBrowseModule": {
                "meshes": [{"id": "D008175", "term": "Lung Neoplasms"}]
            }
        },
        "documentSection": {
            "largeDocumentModule": {
                "largeDocs": [{"filename": f"{nct_id}_protocol.pdf"}]
            }
        },
        "hasResults": has_results,
    }
    (json_dir / f"{nct_id}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_empty_sources_preserve_output_schema(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """Valid empty CSV + empty JSON dir should return an empty frame with full OUTPUT_SCHEMA."""
    csv_path = tmp_path / "empty.csv"
    csv_path.write_text("NCT Number\n", encoding="utf-8")
    frame, stats = harmonize_data(
        csv_path,
        tmp_path,
        {"overlap": set(), "json_only": set(), "csv_only": set()},
        strategy,
    )
    assert frame.is_empty()
    assert frame.columns == list(OUTPUT_SCHEMA)
    assert frame.schema["nct_id"] == pl.String
    assert frame.schema["processing_timestamp"] == pl.Datetime("us")
    assert stats == {
        "input_csv_records": 0,
        "input_json_records": 0,
        "output_records": 0,
    }


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
def test_csv_only_harmonization_succeeds_across_all_strategies(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """CSV-only sources must harmonize without missing-column errors and preserve values."""
    csv_path = tmp_path / "studies.csv"
    _write_csv(
        csv_path,
        [
            {
                "NCT Number": "NCT10000001",
                "Study Title": "CSV Only Oncology Trial",
                "Study Status": "COMPLETED",
                "Study Type": "OBSERVATIONAL",
                "Study Results": "YES",
                "Brief Summary": "CSV summary text",
                "Conditions": "Melanoma|NSCLC",
                "Interventions": "DrugX",
                "Sex": "ALL",
                "Enrollment": "75",
            }
        ],
    )
    overlap = analyze_overlap(csv_path, tmp_path)
    frame, stats = harmonize_data(csv_path, tmp_path, overlap, strategy)

    assert stats == {
        "input_csv_records": 1,
        "input_json_records": 0,
        "output_records": 1,
    }
    assert frame.columns == list(OUTPUT_SCHEMA)
    row = frame.row(0, named=True)
    assert row["nct_id"] == "NCT10000001"
    assert row["title"] == "CSV Only Oncology Trial"
    assert row["official_title"] == "CSV Only Oncology Trial"
    assert row["brief_title"] == "CSV Only Oncology Trial"
    assert row["overall_status"] == "COMPLETED"
    assert row["study_type"] == "OBSERVATIONAL"
    assert row["has_results"] is True
    assert row["conditions"] == ["Melanoma", "NSCLC"]
    assert row["interventions"] == ["DrugX"]
    assert row["enrollment"] == 75
    assert row["data_source"] == DataSource.CSV_ONLY.value


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
def test_json_only_harmonization_succeeds_across_all_strategies(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """JSON-only sources must harmonize without missing-column errors and preserve values."""
    csv_path = tmp_path / "empty.csv"
    _write_csv(csv_path, [])
    _write_json_study(
        tmp_path,
        nct_id="NCT20000002",
        official_title="JSON Official Title",
        brief_title="JSON Brief Title",
        conditions=["Glioblastoma"],
        interventions=["Temozolomide"],
        enrollment=150,
    )
    overlap = analyze_overlap(csv_path, tmp_path)
    frame, stats = harmonize_data(csv_path, tmp_path, overlap, strategy)

    assert stats == {
        "input_csv_records": 0,
        "input_json_records": 1,
        "output_records": 1,
    }
    assert frame.columns == list(OUTPUT_SCHEMA)
    row = frame.row(0, named=True)
    assert row["nct_id"] == "NCT20000002"
    assert row["title"] == "JSON Official Title"
    assert row["official_title"] == "JSON Official Title"
    assert row["brief_title"] == "JSON Brief Title"
    assert row["detailed_description"] == "Detailed protocol for NCT20000002"
    assert row["conditions"] == ["Glioblastoma"]
    assert row["condition_meshes"] == ["Lung Neoplasms"]
    assert row["document_files"] == ["NCT20000002_protocol.pdf"]
    assert row["enrollment"] == 150
    assert row["has_results"] is True
    assert row["data_source"] == DataSource.JSON_ONLY.value


@pytest.mark.parametrize(
    (
        "strategy",
        "expected_official_title",
        "expected_brief_title",
        "expected_status",
        "expected_source",
        "expected_conditions",
    ),
    [
        (
            DeduplicationStrategy.JSON_PRIORITY,
            "JSON Official Overlap",
            "JSON Brief Overlap",
            "RECRUITING",
            DataSource.JSON_PRIORITY.value,
            {"JSON Cond"},
        ),
        (
            DeduplicationStrategy.CSV_PRIORITY,
            "CSV Overlap Title",
            "CSV Overlap Title",
            "COMPLETED",
            DataSource.CSV_PRIORITY.value,
            {"CSV Cond"},
        ),
        (
            DeduplicationStrategy.MERGE_ALL,
            "JSON Official Overlap",
            "JSON Brief Overlap",
            "RECRUITING",
            DataSource.MERGED.value,
            {"JSON Cond", "CSV Cond"},
        ),
    ],
)
def test_overlapping_records_honor_strategy_precedence(
    tmp_path: Path,
    strategy: DeduplicationStrategy,
    expected_official_title: str,
    expected_brief_title: str,
    expected_status: str,
    expected_source: str,
    expected_conditions: set[str],
) -> None:
    """Overlapping CSV/JSON studies must preserve nonblank CSV title and resolve strategy fields."""
    csv_path = tmp_path / "studies.csv"
    _write_csv(
        csv_path,
        [
            {
                "NCT Number": "NCT30000003",
                "Study Title": "CSV Overlap Title",
                "Study Status": "COMPLETED",
                "Study Type": "INTERVENTIONAL",
                "Study Results": "NO",
                "Brief Summary": "CSV overlap summary",
                "Conditions": "CSV Cond",
                "Interventions": "CSV Drug",
                "Sex": "ALL",
                "Enrollment": "40",
            }
        ],
    )
    _write_json_study(
        tmp_path,
        nct_id="NCT30000003",
        official_title="JSON Official Overlap",
        brief_title="JSON Brief Overlap",
        status="RECRUITING",
        conditions=["JSON Cond"],
        interventions=["JSON Drug"],
        enrollment=120,
    )
    overlap = analyze_overlap(csv_path, tmp_path)
    frame, stats = harmonize_data(csv_path, tmp_path, overlap, strategy)

    assert stats == {
        "input_csv_records": 1,
        "input_json_records": 1,
        "output_records": 1,
    }
    row = frame.row(0, named=True)
    assert row["nct_id"] == "NCT30000003"
    assert row["title"] == "CSV Overlap Title"
    assert row["official_title"] == expected_official_title
    assert row["brief_title"] == expected_brief_title
    assert row["overall_status"] == expected_status
    assert row["data_source"] == expected_source
    assert set(row["conditions"]) == expected_conditions


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
def test_mixed_sources_preserve_per_record_provenance_and_sharding(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """Mixed CSV-only, JSON-only, and overlapping records must all harmonize and shard cleanly."""
    csv_path = tmp_path / "studies.csv"
    _write_csv(
        csv_path,
        [
            {
                "NCT Number": "NCT40000001",
                "Study Title": "CSV Only Mixed",
                "Study Status": "COMPLETED",
                "Study Type": "OBSERVATIONAL",
                "Study Results": "NO",
                "Brief Summary": "CSV only",
                "Conditions": "Asthma",
                "Interventions": "Inhaler",
                "Sex": "ALL",
                "Enrollment": "50",
            },
            {
                "NCT Number": "NCT40000002",
                "Study Title": "Overlap CSV Mixed",
                "Study Status": "COMPLETED",
                "Study Type": "INTERVENTIONAL",
                "Study Results": "YES",
                "Brief Summary": "Overlap CSV",
                "Conditions": "Diabetes",
                "Interventions": "Metformin",
                "Sex": "ALL",
                "Enrollment": "80",
            },
        ],
    )
    _write_json_study(
        tmp_path,
        nct_id="NCT40000002",
        official_title="Overlap JSON Mixed",
        brief_title="Overlap Brief",
        conditions=["Type 2 Diabetes"],
        interventions=["Semaglutide"],
        enrollment=160,
    )
    _write_json_study(
        tmp_path,
        nct_id="NCT40000003",
        official_title="JSON Only Mixed",
        brief_title="JSON Only Brief",
        conditions=["Hypertension"],
        interventions=["Lisinopril"],
        enrollment=95,
    )

    overlap = analyze_overlap(csv_path, tmp_path)
    assert overlap["overlap"] == {"NCT40000002"}
    assert overlap["csv_only"] == {"NCT40000001"}
    assert overlap["json_only"] == {"NCT40000003"}

    frame, stats = harmonize_data(csv_path, tmp_path, overlap, strategy)
    assert stats == {
        "input_csv_records": 2,
        "input_json_records": 2,
        "output_records": 3,
    }

    by_id = {row["nct_id"]: row for row in frame.iter_rows(named=True)}
    assert set(by_id) == {"NCT40000001", "NCT40000002", "NCT40000003"}
    assert by_id["NCT40000001"]["data_source"] == DataSource.CSV_ONLY.value
    assert by_id["NCT40000001"]["title"] == "CSV Only Mixed"
    assert by_id["NCT40000001"]["official_title"] == "CSV Only Mixed"
    assert by_id["NCT40000001"]["brief_title"] == "CSV Only Mixed"
    assert by_id["NCT40000003"]["data_source"] == DataSource.JSON_ONLY.value
    assert by_id["NCT40000003"]["title"] == "JSON Only Mixed"
    assert by_id["NCT40000003"]["official_title"] == "JSON Only Mixed"
    assert by_id["NCT40000003"]["brief_title"] == "JSON Only Brief"
    expected_overlap_source = {
        DeduplicationStrategy.JSON_PRIORITY: DataSource.JSON_PRIORITY.value,
        DeduplicationStrategy.CSV_PRIORITY: DataSource.CSV_PRIORITY.value,
        DeduplicationStrategy.MERGE_ALL: DataSource.MERGED.value,
    }[strategy]
    assert by_id["NCT40000002"]["data_source"] == expected_overlap_source
    assert by_id["NCT40000002"]["title"] == "Overlap CSV Mixed"
    if strategy is DeduplicationStrategy.CSV_PRIORITY:
        assert by_id["NCT40000002"]["official_title"] == "Overlap CSV Mixed"
        assert by_id["NCT40000002"]["brief_title"] == "Overlap CSV Mixed"
    else:
        assert by_id["NCT40000002"]["official_title"] == "Overlap JSON Mixed"
        assert by_id["NCT40000002"]["brief_title"] == "Overlap Brief"

    shards = create_shards(frame, shard_count=2, output_dir=tmp_path / "out")
    assert sum(shard["record_count"] for shard in shards) == 3
    reloaded_shards = pl.concat([pl.read_parquet(shard["path"]) for shard in shards])
    reloaded_by_id = {
        row["nct_id"]: row for row in reloaded_shards.iter_rows(named=True)
    }
    assert reloaded_by_id["NCT40000002"]["title"] == "Overlap CSV Mixed"


@pytest.mark.parametrize(
    ("bad_overlap", "expected_exc"),
    [
        ({}, ValueError),
        ({"overlap": set(), "csv_only": set()}, ValueError),
        ({"overlap": [], "csv_only": set(), "json_only": set()}, TypeError),
        ({"overlap": {""}, "csv_only": set(), "json_only": set()}, ValueError),
    ],
    ids=["empty-dict", "missing-key", "non-set-value", "empty-nct-id"],
)
def test_harmonize_data_rejects_malformed_overlap_metadata(
    tmp_path: Path, bad_overlap: Any, expected_exc: type[Exception]
) -> None:
    """Malformed or incomplete overlap metadata must fail closed rather than returning empty."""
    csv_path = tmp_path / "empty.csv"
    _write_csv(csv_path, [])
    with pytest.raises(expected_exc):
        harmonize_data(
            csv_path,
            tmp_path,
            bad_overlap,
            DeduplicationStrategy.JSON_PRIORITY,
        )


def test_harmonize_data_rejects_missing_input_paths(tmp_path: Path) -> None:
    """Missing CSV file or JSON directory must raise FileNotFoundError."""
    valid_overlap: OverlapInput = {
        "overlap": set(),
        "csv_only": set(),
        "json_only": set(),
    }
    with pytest.raises(FileNotFoundError, match="CSV file not found"):
        harmonize_data(
            tmp_path / "missing.csv",
            tmp_path,
            valid_overlap,
            DeduplicationStrategy.JSON_PRIORITY,
        )

    csv_path = tmp_path / "empty.csv"
    _write_csv(csv_path, [])
    with pytest.raises(FileNotFoundError, match="JSON directory not found"):
        harmonize_data(
            csv_path,
            tmp_path / "missing_dir",
            valid_overlap,
            DeduplicationStrategy.JSON_PRIORITY,
        )


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
def test_title_only_json_fixture_populates_canonical_title_across_all_strategies(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """Title-only JSON-only studies must preserve canonical title for NLP/embedding columns."""
    assert _TITLE_ONLY_FIXTURE.is_file(), f"Missing fixture: {_TITLE_ONLY_FIXTURE}"
    csv_path = tmp_path / "empty.csv"
    _write_csv(csv_path, [])
    json_dir = tmp_path / "json"
    json_dir.mkdir()
    shutil.copy(_TITLE_ONLY_FIXTURE, json_dir / "NCT99990001.json")

    overlap = analyze_overlap(csv_path, json_dir)
    assert overlap["json_only"] == {"NCT99990001"}
    frame, stats = harmonize_data(csv_path, json_dir, overlap, strategy)

    assert stats["output_records"] == 1
    row = frame.row(0, named=True)
    assert row["nct_id"] == "NCT99990001"
    assert row["title"] == "Official EGFR Biomarker Trial"
    assert row["official_title"] == "Official EGFR Biomarker Trial"
    assert row["brief_title"] == "Brief EGFR Trial"
    assert row["brief_summary"] is None
    assert row["detailed_description"] is None
    assert row["data_source"] == DataSource.JSON_ONLY.value

    # Verify the exact production NLP and embedding columns carry non-empty,
    # non-duplicated text from this harmonized row.
    nlp_text = " ".join(str(row[col]) for col in NLP_TEXT_COLUMNS if row[col])
    emb_text = " ".join(str(row[col]) for col in EMBEDDING_TEXT_COLUMNS if row[col])
    assert nlp_text == "Official EGFR Biomarker Trial"
    assert emb_text == "Official EGFR Biomarker Trial"


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
def test_brief_title_only_json_falls_back_cleanly_to_brief_title(
    tmp_path: Path, strategy: DeduplicationStrategy
) -> None:
    """When officialTitle is absent or blank, canonical title falls back to briefTitle."""
    csv_path = tmp_path / "empty.csv"
    _write_csv(csv_path, [])
    json_dir = tmp_path / "json"
    json_dir.mkdir()
    (json_dir / "NCT99990002.json").write_text(
        json.dumps(
            {
                "protocolSection": {
                    "identificationModule": {
                        "nctId": "NCT99990002",
                        "officialTitle": "   ",
                        "briefTitle": "Fallback Brief Title Study",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    overlap = analyze_overlap(csv_path, json_dir)
    frame, _ = harmonize_data(csv_path, json_dir, overlap, strategy)
    row = frame.row(0, named=True)
    assert row["title"] == "Fallback Brief Title Study"
    assert row["brief_title"] == "Fallback Brief Title Study"
    assert row["data_source"] == DataSource.JSON_ONLY.value


def test_merge_all_preserves_distinct_csv_and_json_source_titles() -> None:
    """apply_merge_coalescing must preserve CSV title alongside JSON title fields."""
    joined = pl.DataFrame(
        {
            "nct_id": ["NCT99990003"],
            "title": ["CSV Source Title"],
            "json_official_title": ["JSON Official Title"],
            "json_brief_title": ["JSON Brief Title"],
            "overall_status": ["COMPLETED"],
            "json_overall_status": ["RECRUITING"],
            "study_type": ["INTERVENTIONAL"],
            "json_study_type": ["INTERVENTIONAL"],
            "brief_summary": ["CSV summary"],
            "json_brief_summary": ["JSON summary"],
            "json_detailed_description": ["JSON detail"],
            "conditions": [["Asthma"]],
            "json_conditions": [["COPD"]],
            "interventions": [["DrugA"]],
            "json_interventions": [["DrugB"]],
            "json_condition_meshes": [["MeshA"]],
            "sex": ["ALL"],
            "json_sex": ["ALL"],
            "enrollment": [10],
            "json_enrollment": [20],
            "has_results": [False],
            "json_has_results": [True],
            "json_document_files": [["a.pdf"]],
        }
    )
    merged = apply_merge_coalescing(joined)
    row = merged.row(0, named=True)
    assert row["title"] == "CSV Source Title"
    assert row["official_title"] == "JSON Official Title"
    assert row["brief_title"] == "JSON Brief Title"
    assert row["csv_title"] == "CSV Source Title"
    assert row["json_official_title_preserved"] == "JSON Official Title"
    assert row["json_brief_title_preserved"] == "JSON Brief Title"


@pytest.mark.parametrize(
    (
        "strategy",
        "expected_title",
        "expected_official_title",
        "expected_brief_title",
        "expected_source",
    ),
    [
        (
            DeduplicationStrategy.JSON_PRIORITY,
            "CSV Source Title",
            "JSON Official Title",
            "JSON Brief Title",
            DataSource.JSON_PRIORITY.value,
        ),
        (
            DeduplicationStrategy.MERGE_ALL,
            "CSV Source Title",
            "JSON Official Title",
            "JSON Brief Title",
            DataSource.MERGED.value,
        ),
        (
            DeduplicationStrategy.CSV_PRIORITY,
            "CSV Source Title",
            "CSV Source Title",
            "CSV Source Title",
            DataSource.CSV_PRIORITY.value,
        ),
    ],
)
def test_overlapping_three_distinct_titles_survive_harmonization_and_parquet_round_trip(
    tmp_path: Path,
    strategy: DeduplicationStrategy,
    expected_title: str,
    expected_official_title: str,
    expected_brief_title: str,
    expected_source: str,
) -> None:
    """Complete harmonization + Parquet round trip must retain CSV and JSON titles without schema drift."""
    csv_path = tmp_path / "studies.csv"
    _write_csv(
        csv_path,
        [
            {
                "NCT Number": "NCT99990003",
                "Study Title": "CSV Source Title",
                "Study Status": "COMPLETED",
                "Study Type": "INTERVENTIONAL",
                "Study Results": "NO",
                "Brief Summary": "CSV Summary",
                "Conditions": "Asthma",
                "Interventions": "DrugA",
                "Sex": "ALL",
                "Enrollment": "40",
            }
        ],
    )
    json_dir = tmp_path / "json"
    json_dir.mkdir()
    _write_json_study(
        json_dir,
        nct_id="NCT99990003",
        official_title="JSON Official Title",
        brief_title="JSON Brief Title",
        status="RECRUITING",
        conditions=["COPD"],
        interventions=["DrugB"],
        enrollment=120,
    )

    overlap = analyze_overlap(csv_path, json_dir)
    frame, stats = harmonize_data(csv_path, json_dir, overlap, strategy)

    assert stats == {
        "input_csv_records": 1,
        "input_json_records": 1,
        "output_records": 1,
    }
    assert frame.columns == list(OUTPUT_SCHEMA)
    assert "csv_title" not in frame.columns

    parquet_path = tmp_path / f"harmonized_{strategy.value}.parquet"
    frame.write_parquet(parquet_path)
    reloaded = pl.read_parquet(parquet_path)

    assert reloaded.equals(frame)
    assert reloaded.columns == list(OUTPUT_SCHEMA)
    assert reloaded.schema == frame.schema

    row = reloaded.row(0, named=True)
    assert row["nct_id"] == "NCT99990003"
    assert row["title"] == expected_title
    assert row["official_title"] == expected_official_title
    assert row["brief_title"] == expected_brief_title
    assert row["data_source"] == expected_source


@pytest.mark.parametrize("strategy", _ALL_STRATEGIES)
@pytest.mark.parametrize(
    (
        "csv_title",
        "json_official_title",
        "json_brief_title",
        "expected_title",
        "expected_official_title",
        "expected_brief_title",
    ),
    [
        (
            "   ",
            "JSON Official Fallback",
            "JSON Brief Fallback",
            "JSON Official Fallback",
            "JSON Official Fallback",
            "JSON Brief Fallback",
        ),
        (
            "",
            "   ",
            "JSON Brief Only Fallback",
            "JSON Brief Only Fallback",
            None,
            "JSON Brief Only Fallback",
        ),
    ],
    ids=["blank-csv-to-official", "empty-csv-and-blank-official-to-brief"],
)
def test_blank_csv_title_falls_back_to_json_titles_and_survives_parquet(
    tmp_path: Path,
    strategy: DeduplicationStrategy,
    csv_title: str,
    json_official_title: str,
    json_brief_title: str,
    expected_title: str,
    expected_official_title: str | None,
    expected_brief_title: str,
) -> None:
    """Blank or empty CSV title on overlapping records must fall back to JSON official then brief title."""
    csv_path = tmp_path / "studies.csv"
    _write_csv(
        csv_path,
        [
            {
                "NCT Number": "NCT99990004",
                "Study Title": csv_title,
                "Study Status": "COMPLETED",
                "Study Type": "INTERVENTIONAL",
                "Study Results": "NO",
                "Brief Summary": "CSV summary",
                "Conditions": "Asthma",
                "Interventions": "DrugA",
                "Sex": "ALL",
                "Enrollment": "40",
            }
        ],
    )
    json_dir = tmp_path / "json"
    json_dir.mkdir()
    _write_json_study(
        json_dir,
        nct_id="NCT99990004",
        official_title=json_official_title,
        brief_title=json_brief_title,
    )

    overlap = analyze_overlap(csv_path, json_dir)
    frame, _ = harmonize_data(csv_path, json_dir, overlap, strategy)

    assert frame.columns == list(OUTPUT_SCHEMA)
    parquet_path = tmp_path / f"blank_csv_{strategy.value}.parquet"
    frame.write_parquet(parquet_path)
    reloaded = pl.read_parquet(parquet_path)
    assert reloaded.equals(frame)

    row = reloaded.row(0, named=True)
    assert row["nct_id"] == "NCT99990004"
    assert row["title"] == expected_title
    assert row["official_title"] == expected_official_title
    assert row["brief_title"] == expected_brief_title
    expected_source = {
        DeduplicationStrategy.JSON_PRIORITY: DataSource.JSON_PRIORITY.value,
        DeduplicationStrategy.CSV_PRIORITY: DataSource.CSV_PRIORITY.value,
        DeduplicationStrategy.MERGE_ALL: DataSource.MERGED.value,
    }[strategy]
    assert row["data_source"] == expected_source
