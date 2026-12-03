"""Execute real preparation and joins against local input files."""

from pathlib import Path

import polars as pl
import pytest

from clintrai.metaflow.harmonization import harmonize_data
from clintrai.models.types import DeduplicationStrategy
from clintrai.processing.schema import OUTPUT_SCHEMA


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_empty_sources_preserve_output_schema(tmp_path: Path) -> None:
    csv_path = tmp_path / "empty.csv"
    csv_path.write_text("NCT Number\n")
    frame, stats = harmonize_data(
        csv_path,
        tmp_path,
        {"overlap": set(), "json_only": set(), "csv_only": set()},
        DeduplicationStrategy.JSON_PRIORITY,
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
