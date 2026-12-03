# clintrai/metaflow/harmonization.py
"""Data harmonization logic for clinical trials pipeline."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, TypedDict

from loguru import logger
import polars as pl

from clintrai.models.types import (
    CSVFieldName,
    DataSource,
    DeduplicationStrategy,
    HarmonizedFieldName,
    JSONSourceField,
)
from clintrai.processing.preparation import prepare_csv_df, prepare_json_df
from clintrai.processing.schema import OUTPUT_SCHEMA, finalize_and_enforce_schema
from clintrai.processing.strategies import (
    apply_csv_priority_coalescing,
    apply_json_priority_coalescing,
    apply_merge_coalescing,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class OverlapStats(TypedDict):
    """Overlap statistics between CSV and JSON clinical trial sources."""

    csv_total: int
    json_total: int
    overlap_count: int
    csv_only_count: int
    json_only_count: int
    overlap_percentage: float
    csv_nct_ids: set[str]
    json_nct_ids: set[str]
    overlap: set[str]
    csv_only: set[str]
    json_only: set[str]


class OverlapInput(TypedDict):
    """Required overlap key sets consumed by harmonize_data."""

    overlap: set[str]
    csv_only: set[str]
    json_only: set[str]


_REQUIRED_OVERLAP_KEYS: tuple[str, ...] = ("overlap", "csv_only", "json_only")
_HAS_CSV_COL = "_has_csv_source"
_HAS_JSON_COL = "_has_json_source"


def _extract_required_overlap_sets(
    overlap_stats: Mapping[str, object],
) -> tuple[set[str], set[str], set[str]]:
    """Validate and extract required overlap ID sets fail-closed."""
    if not isinstance(overlap_stats, Mapping):
        raise TypeError("overlap_stats must be a mapping")
    missing = [key for key in _REQUIRED_OVERLAP_KEYS if key not in overlap_stats]
    if missing:
        raise ValueError("overlap_stats missing required key(s): " + ", ".join(missing))

    validated: dict[str, set[str]] = {}
    for key in _REQUIRED_OVERLAP_KEYS:
        raw_value = overlap_stats[key]
        if not isinstance(raw_value, set | frozenset):
            raise TypeError(
                f"overlap_stats[{key!r}] must be a set of NCT IDs, "
                f"got {type(raw_value).__name__}"
            )
        if not all(isinstance(item, str) and item.strip() for item in raw_value):
            raise ValueError(
                f"overlap_stats[{key!r}] must contain only non-empty string NCT IDs"
            )
        validated[key] = set(raw_value)

    return validated["overlap"], validated["csv_only"], validated["json_only"]


class StrategyConfig(TypedDict):
    """Coalescing function and data-source Polars expression for a strategy."""

    coalesce_func: Callable[[pl.DataFrame], pl.DataFrame]
    source_logic: pl.Expr


class HarmonizationStats(TypedDict, total=False):
    """Record counts and optional output path from harmonization."""

    input_csv_records: int
    input_json_records: int
    output_records: int
    output_path: str


class ShardMetadata(TypedDict):
    """Metadata for a persisted Parquet shard."""

    shard_id: int
    path: str
    record_count: int


def analyze_overlap(csv_path: Path, json_dir: Path) -> OverlapStats:
    """
    Analyze overlap between CSV and JSON data sources.

    Args:
        csv_path: Path to CSV file
        json_dir: Path to JSON directory

    Returns:
        dict: Statistics about data overlap
    """
    logger.info("Analyzing data overlap between CSV and JSON sources")

    # Get NCT IDs from CSV using enum for column name
    csv_lf = pl.scan_csv(csv_path)
    csv_nct_ids: set[str] = set(
        csv_lf.select(CSVFieldName.NCT_NUMBER.value)
        .collect()
        .get_column(CSVFieldName.NCT_NUMBER.value)
        .to_list()
    )

    # Get NCT IDs from JSON files
    json_files = list(json_dir.glob("NCT*.json"))
    json_nct_ids = {f.stem for f in json_files}

    # Calculate overlap
    overlap = csv_nct_ids & json_nct_ids
    csv_only = csv_nct_ids - json_nct_ids
    json_only = json_nct_ids - overlap

    stats: OverlapStats = {
        "csv_total": len(csv_nct_ids),
        "json_total": len(json_nct_ids),
        "overlap_count": len(overlap),
        "csv_only_count": len(csv_only),
        "json_only_count": len(json_only),
        "overlap_percentage": (
            (len(overlap) / len(csv_nct_ids)) * 100 if csv_nct_ids else 0.0
        ),
        "csv_nct_ids": csv_nct_ids,
        "json_nct_ids": json_nct_ids,
        "overlap": overlap,
        "csv_only": csv_only,
        "json_only": json_only,
    }

    logger.info(
        f"Found {stats['csv_total']:,} CSV studies, "
        f"{stats['json_total']:,} JSON studies, "
        f"{stats['overlap_count']:,} overlapping"
    )

    return stats


def get_strategy_config(strategy: DeduplicationStrategy) -> StrategyConfig:
    """
    Get configuration for deduplication strategy.

    Args:
        strategy: DeduplicationStrategy enum

    Returns:
        dict: Configuration with coalesce function and source logic
    """
    has_json = pl.col(_HAS_JSON_COL).fill_null(False)
    has_csv = pl.col(_HAS_CSV_COL).fill_null(False)
    strategies: dict[DeduplicationStrategy, StrategyConfig] = {
        DeduplicationStrategy.JSON_PRIORITY: {
            "coalesce_func": apply_json_priority_coalescing,
            "source_logic": pl.when(has_json & has_csv)
            .then(pl.lit(DataSource.JSON_PRIORITY.value))
            .when(has_json)
            .then(pl.lit(DataSource.JSON_ONLY.value))
            .otherwise(pl.lit(DataSource.CSV_ONLY.value)),
        },
        DeduplicationStrategy.CSV_PRIORITY: {
            "coalesce_func": apply_csv_priority_coalescing,
            "source_logic": pl.when(has_json & has_csv)
            .then(pl.lit(DataSource.CSV_PRIORITY.value))
            .when(has_csv)
            .then(pl.lit(DataSource.CSV_ONLY.value))
            .otherwise(pl.lit(DataSource.JSON_ONLY.value)),
        },
        DeduplicationStrategy.MERGE_ALL: {
            "coalesce_func": apply_merge_coalescing,
            "source_logic": pl.when(has_json & has_csv)
            .then(pl.lit(DataSource.MERGED.value))
            .when(has_json)
            .then(pl.lit(DataSource.JSON_ONLY.value))
            .otherwise(pl.lit(DataSource.CSV_ONLY.value)),
        },
    }

    return strategies[strategy]


def harmonize_data(
    csv_path: Path,
    json_dir: Path,
    overlap_stats: OverlapStats | OverlapInput,
    strategy: DeduplicationStrategy,
) -> tuple[pl.DataFrame, HarmonizationStats]:
    """
    Harmonize CSV and JSON data using selected deduplication strategy.

    Args:
        csv_path: Path to CSV file
        json_dir: Path to JSON directory
        overlap_stats: Dictionary with overlap analysis results
        strategy: DeduplicationStrategy enum

    Returns:
        tuple: (harmonized_dataframe, statistics_dict)
    """
    logger.info(f"Harmonizing data with {strategy.value} strategy")

    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")
    if not json_dir.is_dir():
        raise FileNotFoundError(f"JSON directory not found: {json_dir}")

    overlap_ids, csv_only_ids, json_only_ids = _extract_required_overlap_sets(
        overlap_stats
    )

    # Prepare data and attach source presence flags before full outer join
    json_df = prepare_json_df(json_dir, overlap_ids | json_only_ids).with_columns(
        pl.lit(True).alias(_HAS_JSON_COL)
    )
    csv_df = prepare_csv_df(
        pl.scan_csv(csv_path), overlap_ids | csv_only_ids
    ).with_columns(pl.lit(True).alias(_HAS_CSV_COL))

    logger.debug(f"Prepared {len(csv_df)} CSV records and {len(json_df)} JSON records")

    # Get strategy configuration
    strategy_config = get_strategy_config(strategy)

    # Merge dataframes
    merged_df = csv_df.join(
        json_df,
        left_on=HarmonizedFieldName.NCT_ID.value,
        right_on=JSONSourceField.JSON_NCT_ID.value,
        how="full",
        coalesce=True,
    )

    if len(merged_df) == 0:
        logger.warning("No data after merge, creating empty dataset")
        harmonized_df = pl.DataFrame(schema=OUTPUT_SCHEMA)
    else:
        # Apply coalescing strategy
        final_df: pl.DataFrame = merged_df.pipe(strategy_config["coalesce_func"])
        final_df = final_df.with_columns(
            strategy_config["source_logic"].alias("data_source")
        )

        # Enforce schema
        harmonized_df = finalize_and_enforce_schema(final_df)

    stats: HarmonizationStats = {
        "input_csv_records": len(csv_df),
        "input_json_records": len(json_df),
        "output_records": len(harmonized_df),
    }

    logger.info(f"Harmonized {len(harmonized_df):,} records")

    return harmonized_df, stats


def create_shards(
    dataframe: pl.DataFrame, shard_count: int, output_dir: Path
) -> list[ShardMetadata]:
    """
    Create data shards for parallel processing.

    Args:
        dataframe: Polars DataFrame to shard
        shard_count: Number of shards to create
        output_dir: Output directory for shards

    Returns:
        list: List of shard metadata dictionaries
    """
    logger.info(f"Creating {shard_count} shards for parallel processing")

    # Add shard assignments using hash of NCT ID
    df_with_shards = dataframe.with_columns(
        (pl.col(HarmonizedFieldName.NCT_ID.value).hash() % shard_count).alias(
            "shard_id"
        )
    )

    # Create shard directory
    shard_dir = output_dir / "sharded"
    shard_dir.mkdir(parents=True, exist_ok=True)

    # Create and save each shard
    shards: list[ShardMetadata] = []
    for shard_id in range(shard_count):
        shard_data = df_with_shards.filter(pl.col("shard_id") == shard_id)
        if len(shard_data) > 0:
            shard_path = shard_dir / f"shard_{shard_id:03d}.parquet"
            shard_data.write_parquet(shard_path)

            shards.append(
                {
                    "shard_id": shard_id,
                    "path": str(shard_path),
                    "record_count": len(shard_data),
                }
            )

    logger.info(f"Created {len(shards)} non-empty shards")
    return shards
