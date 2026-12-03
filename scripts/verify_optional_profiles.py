"""Offline functional qualification for clintrAI optional dependency profiles.

Exercises actual supported functional boundaries for `nlp`, `ml`, and
`orchestration` profiles using blank spaCy + deterministic EntityRuler,
synthetic embedding vectors, and temporary Parquet fixtures without model
downloads, inference, live ingestion, or database provisioning.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any

import numpy as np
import polars as pl

from clintrai.processing.schema import EMBEDDING_TEXT_COLUMNS, NLP_TEXT_COLUMNS

_TITLE_ONLY_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "tests"
    / "fixtures"
    / "studies"
    / "NCT99990001.json"
)


def _build_offline_spacy_model() -> Any:
    """Create a deterministic offline spaCy pipeline with an EntityRuler."""
    import spacy
    from spacy.pipeline import EntityRuler

    nlp = spacy.blank("en")
    ruler = nlp.add_pipe("entity_ruler")
    if not isinstance(ruler, EntityRuler):
        raise TypeError(f"Expected spaCy EntityRuler, got {type(ruler).__name__}")
    ruler.add_patterns(
        [
            {"label": "BIOMARKER", "pattern": "EGFR"},
            {"label": "DRUG", "pattern": "Osimertinib"},
        ]
    )
    return nlp


def verify_nlp_profile(*, isolated_check: bool = False) -> None:
    """Qualify NLP shard processing, native Polars schema, Parquet round trip, and aggregation."""
    if isolated_check:
        for excluded in ("torch", "sentence_transformers", "metaflow", "airflow"):
            if importlib.util.find_spec(excluded) is not None:
                raise AssertionError(f"Unexpected package in nlp-only env: {excluded}")

    from clintrai.metaflow.nlp_processing import (
        NLP_OUTPUT_SCHEMA,
        combine_nlp_results,
        extract_nlp_features,
        process_shard,
    )

    nlp = _build_offline_spacy_model()
    direct = extract_nlp_features(
        "EGFR placebo Osimertinib EGFR therapy",
        nlp,
        stop_words={"placebo"},
    )
    assert direct["token_count"] == 4, direct
    assert direct["unique_tokens"] == 3, direct
    assert abs(direct["lexical_diversity"] - 0.75) < 1e-9, direct
    assert "placebo" not in direct["top_words"], direct
    assert direct["top_words"]["egfr"] == 2, direct
    assert direct["entity_count"] == 3, direct

    with tempfile.TemporaryDirectory(prefix="clintrai-nlp-profile-") as tmp:
        tmp_path = Path(tmp)
        shard_path = tmp_path / "shard_000.parquet"
        pl.DataFrame(
            {
                "nct_id": ["NCT0001", "NCT0002", "NCT0003"],
                "title": ["EGFR Osimertinib trial", "", "   "],
                "brief_summary": [
                    "placebo EGFR therapy",
                    "!!! 12345",
                    None,
                ],
                "detailed_description": [None, "", None],
            }
        ).write_parquet(shard_path)

        processed = process_shard(
            shard_path,
            NLP_TEXT_COLUMNS,
            nlp,
            stop_words={"placebo"},
        )
        assert dict(processed.schema) == NLP_OUTPUT_SCHEMA, processed.schema
        assert all(dtype != pl.Object for dtype in processed.dtypes)

        # Parquet write/read round trip must succeed and preserve nested structs exactly.
        out_parquet = tmp_path / "nlp_shard_out.parquet"
        processed.write_parquet(out_parquet)
        reloaded = pl.read_parquet(out_parquet)
        assert reloaded.equals(processed), (reloaded, processed)

        rows = {row["nct_id"]: row for row in reloaded.iter_rows(named=True)}
        assert rows["NCT0001"]["token_count"] == 5
        assert rows["NCT0001"]["unique_tokens"] == 4
        assert rows["NCT0001"]["entity_count"] == 3
        top_words_map = {
            entry["word"]: entry["count"] for entry in rows["NCT0001"]["top_words"]
        }
        assert top_words_map["egfr"] == 2
        assert "placebo" not in top_words_map
        entity_pairs = [
            (entry["text"], entry["label"])
            for entry in rows["NCT0001"]["named_entities"]
        ]
        assert ("EGFR", "BIOMARKER") in entity_pairs
        assert ("Osimertinib", "DRUG") in entity_pairs

        # Non-alpha & empty rows produce zero counts and empty native lists.
        assert rows["NCT0002"]["token_count"] == 0
        assert rows["NCT0002"]["top_words"] == []
        assert rows["NCT0002"]["named_entities"] == []
        assert rows["NCT0003"]["token_count"] == 0
        assert rows["NCT0003"]["lexical_diversity"] == 0.0
        assert rows["NCT0003"]["named_entities"] == []

        # Empty input shard round trip.
        empty_shard = tmp_path / "shard_empty.parquet"
        pl.DataFrame(
            schema={
                "nct_id": pl.String,
                "title": pl.String,
                "brief_summary": pl.String,
            }
        ).write_parquet(empty_shard)
        empty_processed = process_shard(
            empty_shard, ["title", "brief_summary"], nlp, stop_words=set()
        )
        assert empty_processed.is_empty()
        assert dict(empty_processed.schema) == NLP_OUTPUT_SCHEMA

        # Aggregation across populated + empty shards and empty list.
        combined, stats = combine_nlp_results([reloaded, empty_processed])
        assert len(combined) == 3
        assert stats["total_processed"] == 3
        assert stats["total_unique_entities"] == 3
        combined_path = tmp_path / "nlp_combined.parquet"
        combined.write_parquet(combined_path)
        assert pl.read_parquet(combined_path).equals(combined)

        empty_combined, empty_stats = combine_nlp_results([])
        assert empty_combined.is_empty()
        assert dict(empty_combined.schema) == NLP_OUTPUT_SCHEMA
        assert empty_stats["total_processed"] == 0

    print("NLP_PROFILE_QUALIFIED")


def verify_ml_profile(*, isolated_check: bool = False) -> None:
    """Qualify ML text preparation, synthetic vector embeddings, and Parquet round trip."""
    if isolated_check:
        for excluded in ("spacy", "nltk", "metaflow", "airflow"):
            if importlib.util.find_spec(excluded) is not None:
                raise AssertionError(f"Unexpected package in ml-only env: {excluded}")

    from clintrai.metaflow import embeddings as emb_mod

    df = pl.DataFrame(
        {
            "nct_id": ["NCT1001", "NCT1002", "NCT1003"],
            "title": ["Oncology Study", "", "Cardiology Study"],
            "brief_summary": ["a" * 600, "   ", "Heart failure trial"],
        }
    )
    texts, nct_ids = emb_mod.prepare_texts_for_embedding(
        df, EMBEDDING_TEXT_COLUMNS, max_length=12
    )
    assert nct_ids == ["NCT1001", "NCT1003"], nct_ids
    assert texts[0] == "Oncology Study " + ("a" * 12)
    assert texts[1] == "Cardiology Study " + "Heart failure trial"[:12]

    empty_df = emb_mod.create_empty_embeddings_dataframe()
    assert empty_df.is_empty()
    assert empty_df.columns == ["nct_id", "embedding"]

    class _SyntheticEncoder:
        def encode(
            self,
            inputs: list[str],
            *,
            batch_size: int = 32,
            show_progress_bar: bool = True,
            convert_to_tensor: bool = False,
        ) -> Any:
            _ = (batch_size, show_progress_bar, convert_to_tensor)
            return np.asarray(
                [[float(idx + 1), 0.5, 0.25] for idx in range(len(inputs))],
                dtype=np.float64,
            )

    def _load_synthetic(model_name: str, device: str | None = None) -> tuple[Any, str]:
        _ = (model_name, device)
        return _SyntheticEncoder(), "cpu"

    original_loader = emb_mod.load_embedding_model
    emb_mod.load_embedding_model = _load_synthetic
    try:
        emb_df, stats = emb_mod.generate_embeddings(
            df,
            model_name="synthetic-offline",
            text_columns=EMBEDDING_TEXT_COLUMNS,
            batch_size=2,
            device="cpu",
        )
    finally:
        emb_mod.load_embedding_model = original_loader

    assert stats["total_embeddings"] == 2, stats
    assert stats["embedding_dimension"] == 3, stats
    assert stats["device"] == "cpu"

    with tempfile.TemporaryDirectory(prefix="clintrai-ml-profile-") as tmp:
        out_path = Path(tmp) / "embeddings.parquet"
        emb_df.write_parquet(out_path)
        reloaded = pl.read_parquet(out_path)
        assert reloaded.equals(emb_df)

    print("ML_PROFILE_QUALIFIED")


def verify_orchestration_profile() -> None:
    """Qualify Metaflow flow structure and offline multi-step workflow execution."""
    from clintrai.config import settings
    from clintrai.metaflow import embeddings as emb_mod
    from clintrai.metaflow.clinical_trials_flow import ClinicalTrialsFlow
    from clintrai.metaflow.harmonization import (
        analyze_overlap,
        create_shards,
        harmonize_data,
    )
    from clintrai.metaflow.nlp_processing import combine_nlp_results, process_shard
    from clintrai.models.types import DeduplicationStrategy

    expected_steps = (
        "start",
        "analyze_data_overlap",
        "harmonize_data",
        "download_documents",
        "create_shards",
        "process_nlp",
        "combine_nlp_results",
        "generate_embeddings",
        "validate_quality",
        "end",
    )
    for step_name in expected_steps:
        assert hasattr(ClinicalTrialsFlow, step_name), f"Missing step {step_name}"
    assert settings.processing.max_concurrent_downloads >= 1
    assert settings.processing.max_document_size_mb >= 1

    # Exercise the non-network workflow steps end-to-end with synthetic fixtures.
    with tempfile.TemporaryDirectory(prefix="clintrai-orch-profile-") as tmp:
        root = Path(tmp)
        csv_path = root / "studies.csv"
        csv_path.write_text(
            "NCT Number,Study Title,Brief Summary\n"
            "NCT9001,EGFR Trial,Osimertinib study\n",
            encoding="utf-8",
        )
        json_dir = root / "json"
        json_dir.mkdir()
        (json_dir / "NCT9002.json").write_text(
            json.dumps(
                {
                    "protocolSection": {
                        "identificationModule": {
                            "nctId": "NCT9002",
                            "officialTitle": "JSON Only EGFR Study",
                            "briefTitle": "JSON Brief",
                        },
                        "descriptionModule": {
                            "briefSummary": "Osimertinib placebo summary"
                        },
                    },
                    "hasResults": False,
                }
            ),
            encoding="utf-8",
        )

        overlap = analyze_overlap(csv_path, json_dir)
        harmonized_df, h_stats = harmonize_data(
            csv_path, json_dir, overlap, DeduplicationStrategy.JSON_PRIORITY
        )
        assert h_stats["output_records"] == 2
        shards = create_shards(harmonized_df, shard_count=2, output_dir=root / "out")
        assert sum(s["record_count"] for s in shards) == 2

        nlp = _build_offline_spacy_model()
        nlp_frames = [
            process_shard(
                shard["path"],
                NLP_TEXT_COLUMNS,
                nlp,
                stop_words={"placebo"},
            )
            for shard in shards
        ]
        combined_nlp, nlp_stats = combine_nlp_results(nlp_frames)
        assert nlp_stats["total_processed"] == 2
        combined_nlp_path = root / "out" / "nlp_combined.parquet"
        combined_nlp.write_parquet(combined_nlp_path)
        assert pl.read_parquet(combined_nlp_path).equals(combined_nlp)

        class _SyntheticEncoder:
            def encode(self, inputs: list[str], **_kwargs: Any) -> Any:
                return np.ones((len(inputs), 4), dtype=np.float64)

        def _load_synthetic_orch(
            model_name: str, device: str | None = None
        ) -> tuple[Any, str]:
            _ = (model_name, device)
            return _SyntheticEncoder(), "cpu"

        original_loader = emb_mod.load_embedding_model
        emb_mod.load_embedding_model = _load_synthetic_orch
        try:
            emb_df, emb_stats = emb_mod.generate_embeddings(
                harmonized_df,
                model_name="synthetic-offline",
                text_columns=EMBEDDING_TEXT_COLUMNS,
                device="cpu",
            )
        finally:
            emb_mod.load_embedding_model = original_loader

        assert emb_stats["total_embeddings"] == 2
        emb_out = root / "out" / "embeddings.parquet"
        emb_df.write_parquet(emb_out)
        assert pl.read_parquet(emb_out).equals(emb_df)

        # Title-only JSON-only fixture control across all three harmonization
        # strategies using the exact production NLP and embedding selections.
        assert _TITLE_ONLY_FIXTURE.is_file(), f"Missing fixture: {_TITLE_ONLY_FIXTURE}"
        empty_csv = root / "title_only_empty.csv"
        empty_csv.write_text("NCT Number,Study Title,Brief Summary\n", encoding="utf-8")
        title_json_dir = root / "title_only_json"
        title_json_dir.mkdir()
        shutil.copy(_TITLE_ONLY_FIXTURE, title_json_dir / "NCT99990001.json")
        title_overlap = analyze_overlap(empty_csv, title_json_dir)

        for strategy in (
            DeduplicationStrategy.JSON_PRIORITY,
            DeduplicationStrategy.CSV_PRIORITY,
            DeduplicationStrategy.MERGE_ALL,
        ):
            strat_dir = root / f"title_only_{strategy.value}"
            t_df, t_stats = harmonize_data(
                empty_csv, title_json_dir, title_overlap, strategy
            )
            assert t_stats["output_records"] == 1
            t_row = t_df.row(0, named=True)
            assert t_row["nct_id"] == "NCT99990001"
            assert t_row["title"] == "Official EGFR Biomarker Trial"
            assert t_row["official_title"] == "Official EGFR Biomarker Trial"
            assert t_row["brief_title"] == "Brief EGFR Trial"
            assert t_row["data_source"] == "json_only"

            t_shards = create_shards(t_df, shard_count=1, output_dir=strat_dir)
            assert len(t_shards) == 1
            t_nlp = process_shard(
                t_shards[0]["path"],
                NLP_TEXT_COLUMNS,
                nlp,
                stop_words={"placebo"},
            )
            t_nlp_row = t_nlp.row(0, named=True)
            assert t_nlp_row["nct_id"] == "NCT99990001"
            # "Official EGFR Biomarker Trial" -> 4 alpha non-stop tokens, no duplication
            assert t_nlp_row["token_count"] == 4, t_nlp_row
            assert t_nlp_row["unique_tokens"] == 4, t_nlp_row
            assert t_nlp_row["entity_count"] == 1, t_nlp_row

            t_texts, t_nct_ids = emb_mod.prepare_texts_for_embedding(
                t_df, EMBEDDING_TEXT_COLUMNS
            )
            assert t_nct_ids == ["NCT99990001"], t_nct_ids
            assert t_texts == ["Official EGFR Biomarker Trial"], t_texts

            emb_mod.load_embedding_model = _load_synthetic_orch
            try:
                t_emb_df, t_emb_stats = emb_mod.generate_embeddings(
                    t_df,
                    model_name="synthetic-offline",
                    text_columns=EMBEDDING_TEXT_COLUMNS,
                    device="cpu",
                )
            finally:
                emb_mod.load_embedding_model = original_loader
            assert t_emb_stats["total_embeddings"] == 1, t_emb_stats
            assert t_emb_df["nct_id"].to_list() == ["NCT99990001"]

    print("ORCHESTRATION_PROFILE_QUALIFIED")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run offline functional qualification for optional clintrAI profiles."
    )
    parser.add_argument(
        "--profile",
        choices=("nlp", "ml", "orchestration", "all"),
        required=True,
    )
    parser.add_argument(
        "--isolated-check",
        action="store_true",
        help="Assert packages from other extras are not installed (for single-extra envs).",
    )
    args = parser.parse_args(argv)

    if args.profile in ("nlp", "all"):
        verify_nlp_profile(isolated_check=args.isolated_check and args.profile == "nlp")
    if args.profile in ("ml", "all"):
        verify_ml_profile(isolated_check=args.isolated_check and args.profile == "ml")
    if args.profile in ("orchestration", "all"):
        verify_orchestration_profile()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
